"""
ReplyPH FastAPI app — Day 4 (production-hardened).

Wires up CORS, rate limiting, the storage adapter, and the spend tracker;
delegates all Anthropic calls to `ai.py`; emits structured logs (JSON in
production, human-readable in dev); and exposes a fat `/api/health` for
Railway's health check.
"""

import asyncio
import logging
import os
import time

from dotenv import load_dotenv

load_dotenv()

from logging_config import configure_logging

configure_logging()

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
from slowapi.util import get_remote_address

from ai import (
    answer_secretary_question,
    generate_briefing,
    generate_chat_reply,
    get_business_data,
)
from security import SpendTracker, generate_session_id, limiter, validate_input
from storage import JSONStorageAdapter, StorageAdapter


VERSION = "0.4.0"
CLEANUP_INTERVAL_SECONDS = 1800  # 30 minutes
CLEANUP_MAX_AGE_HOURS = 2

log = logging.getLogger("replyph")


def _require_env(var: str) -> str:
    """Fail fast with a clear message when a required env var is missing.

    Why: silent misconfiguration is the worst failure mode for a demo —
    the server starts, the first chat request bombs, and you waste minutes
    chasing a stack trace. Crash on boot instead.
    """
    value = os.getenv(var)
    if not value:
        raise RuntimeError(
            f"Missing required environment variable: {var}. "
            f"Copy .env.example to .env and fill it in."
        )
    return value


def _validate_cors_for_env() -> list[str]:
    """Parse `ALLOWED_ORIGINS` and refuse boot in prod with wildcard/empty.

    Why: a wildcard CORS policy on a deployed demo invites credential-less
    abuse from any origin. The demo only ever needs its own domain, so we
    treat misconfiguration as a deploy bug and crash on startup rather than
    serving permissive CORS silently.
    """
    raw = os.getenv("ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000")
    origins = [o.strip() for o in raw.split(",") if o.strip()]
    env = os.getenv("ENVIRONMENT", "development").lower()
    if env == "production":
        if not origins or any(o == "*" for o in origins):
            raise RuntimeError(
                "Production refuses wildcard or missing CORS. "
                "Set ALLOWED_ORIGINS to your specific deployed origin "
                "(e.g. https://your-app.up.railway.app)."
            )
    return origins


_require_env("ANTHROPIC_API_KEY")
ALLOWED_ORIGINS = _validate_cors_for_env()
ENVIRONMENT = os.getenv("ENVIRONMENT", "development").lower()

app = FastAPI(title="ReplyPH Demo API", version=VERSION)
app.state.start_time = time.time()

app.state.limiter = limiter
app.add_middleware(SlowAPIMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

storage: StorageAdapter = JSONStorageAdapter(sessions_dir="sessions")
spend_tracker = SpendTracker(sessions_dir="sessions")
BUSINESS_DATA = get_business_data()


def get_storage() -> StorageAdapter:
    return storage


def get_spend_tracker() -> SpendTracker:
    return spend_tracker


class SessionStartResponse(BaseModel):
    session_id: str
    business_name: str
    owner_name: str
    products_preview: list[str]


class ChatRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=64)
    message: str = Field(..., min_length=1, max_length=500)


class ChatResponse(BaseModel):
    reply: str
    message_count: int


class BriefingRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=64)


class BriefingResponse(BaseModel):
    briefing: str


class SecretaryRequest(BaseModel):
    session_id: str = Field(..., min_length=1, max_length=64)
    question: str = Field(..., min_length=1, max_length=300)


class SecretaryResponse(BaseModel):
    answer: str


class HealthResponse(BaseModel):
    status: str
    version: str
    environment: str
    today_spend_usd: float
    spend_cap_usd: float
    active_sessions: int
    uptime_seconds: int


async def _periodic_cleanup() -> None:
    """Background task: prune session files older than CLEANUP_MAX_AGE_HOURS.

    Runs forever until cancelled at shutdown. Each iteration is wrapped in
    try/except so a single failure doesn't kill the loop — partial outage
    of the disk should not silently grow `sessions/`.
    """
    while True:
        try:
            await asyncio.sleep(CLEANUP_INTERVAL_SECONDS)
            deleted = storage.cleanup_expired_sessions(max_age_hours=CLEANUP_MAX_AGE_HOURS)
            log.info(
                "session_cleanup deleted=%d max_age_hours=%d",
                deleted, CLEANUP_MAX_AGE_HOURS,
                extra={
                    "event": "session_cleanup",
                    "deleted_count": deleted,
                    "max_age_hours": CLEANUP_MAX_AGE_HOURS,
                },
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "session_cleanup_failed",
                extra={"event": "session_cleanup_failed"},
            )


@app.on_event("startup")
async def _startup() -> None:
    os.makedirs("sessions", exist_ok=True)
    deleted = storage.cleanup_expired_sessions(max_age_hours=1)
    log.info(
        "server_ready version=%s environment=%s cleaned=%d",
        VERSION, ENVIRONMENT, deleted,
        extra={
            "event": "server_ready",
            "version": VERSION,
            "environment": ENVIRONMENT,
            "cleaned_on_boot": deleted,
        },
    )
    app.state.cleanup_task = asyncio.create_task(_periodic_cleanup())


@app.on_event("shutdown")
async def _shutdown() -> None:
    task = getattr(app.state, "cleanup_task", None)
    if task is not None:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@app.exception_handler(ValueError)
async def value_error_handler(_: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.exception_handler(RateLimitExceeded)
async def rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    log.info(
        "rate_limit ip=%s endpoint=%s",
        get_remote_address(request), request.url.path,
        extra={
            "event": "rate_limit",
            "ip": get_remote_address(request),
            "endpoint": request.url.path,
        },
    )
    return JSONResponse(
        status_code=429,
        content={"error": f"Rate limit exceeded: {exc.detail}"},
    )


@app.post("/api/session/start", response_model=SessionStartResponse)
@limiter.limit("5/minute")
async def start_session(
    request: Request,
    store: StorageAdapter = Depends(get_storage),
) -> SessionStartResponse:
    session_id = generate_session_id()
    store.create_session(session_id, business_data=BUSINESS_DATA)
    return SessionStartResponse(
        session_id=session_id,
        business_name=BUSINESS_DATA["business_name"],
        owner_name=BUSINESS_DATA["owner_name"],
        products_preview=[p["name"] for p in BUSINESS_DATA["products"][:4]],
    )


@app.post("/api/chat", response_model=ChatResponse)
@limiter.limit("10/minute")
async def chat(
    request: Request,
    body: ChatRequest,
    store: StorageAdapter = Depends(get_storage),
    tracker: SpendTracker = Depends(get_spend_tracker),
) -> ChatResponse:
    user_message = validate_input(body.message, max_length=500)
    if not store.session_exists(body.session_id):
        raise ValueError("Session not found. Call /api/session/start first.")

    history = store.get_messages(body.session_id)
    reply = await generate_chat_reply(body.session_id, user_message, history, tracker)

    store.append_message(body.session_id, "user", user_message)
    store.append_message(body.session_id, "assistant", reply)

    return ChatResponse(reply=reply, message_count=len(history) + 2)


@app.post("/api/briefing", response_model=BriefingResponse)
@limiter.limit("3/minute")
async def briefing(
    request: Request,
    body: BriefingRequest,
    store: StorageAdapter = Depends(get_storage),
    tracker: SpendTracker = Depends(get_spend_tracker),
) -> BriefingResponse:
    if not store.session_exists(body.session_id):
        raise ValueError("Session not found. Call /api/session/start first.")
    history = store.get_messages(body.session_id)
    if len(history) < 3:
        raise ValueError(
            "Need at least 3 messages in this session before generating a briefing."
        )
    text = await generate_briefing(history, tracker)
    return BriefingResponse(briefing=text)


@app.post("/api/secretary", response_model=SecretaryResponse)
@limiter.limit("5/minute")
async def secretary(
    request: Request,
    body: SecretaryRequest,
    store: StorageAdapter = Depends(get_storage),
    tracker: SpendTracker = Depends(get_spend_tracker),
) -> SecretaryResponse:
    question = validate_input(body.question, max_length=300)
    if not store.session_exists(body.session_id):
        raise ValueError("Session not found. Call /api/session/start first.")
    history = store.get_messages(body.session_id)
    if len(history) < 1:
        raise ValueError(
            "Need at least 1 message in this session before asking the secretary."
        )
    text = await answer_secretary_question(question, history, tracker)
    return SecretaryResponse(answer=text)


@app.get("/api/health", response_model=HealthResponse)
def health(
    store: StorageAdapter = Depends(get_storage),
    tracker: SpendTracker = Depends(get_spend_tracker),
) -> HealthResponse:
    return HealthResponse(
        status="ok",
        version=VERSION,
        environment=ENVIRONMENT,
        today_spend_usd=round(tracker.get_today_spend(), 6),
        spend_cap_usd=tracker.daily_cap_usd,
        active_sessions=store.count_active_sessions(),
        uptime_seconds=int(time.time() - app.state.start_time),
    )


app.mount("/", StaticFiles(directory="static", html=True), name="static")


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False)
