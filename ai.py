"""
ReplyPH Anthropic SDK wrapper — the only module that talks to Claude.

Prompt-engineering decisions (worth knowing before tuning anything):

* Temperature differs per endpoint by intent.
    - Buyer chat: 0.7 because a slightly varied, human-feeling Taglish reply is
      better than a robotic deterministic one. Filipino sellers don't repeat
      themselves.
    - Briefing and secretary: 0.3 because these are factual summaries over a
      bounded log. We want the model to count and cite, not improvise.

* History is hard-capped at the last 20 stored messages. Reasons:
    - Token cost grows linearly with history; on a free demo we cap.
    - Anthropic's relevance-vs-distance falls off quickly past ~20 turns
      for short customer chats; the latest few turns dominate the answer.
    - Cap prevents runaway sessions from quietly inflating per-call cost.

* Every API call is sandwiched between `tracker.can_spend(...)` (preflight)
  and `tracker.record_spend(...)` (actual usage). Two reasons:
    - The preflight is a cheap circuit-breaker that costs nothing if we're
      already over the cap.
    - The actual record is keyed off `resp.usage` so the running total is
      based on real input/output tokens, not estimates.

* Each Anthropic call is wrapped in `asyncio.wait_for(..., timeout=15s)` and
  five specific `except` clauses (timeout, RateLimitError, APIConnectionError,
  APIStatusError, fallback Exception). Each branch returns a Taglish fallback
  so the user surface degrades gracefully. Network blips, Anthropic outages,
  and bad keys all produce a friendly bubble in the chat — never a 5xx.

* The Anthropic SDK is isolated to this module. `main.py` never imports
  `anthropic` directly. This way model swaps, prompt changes, and cost
  accounting all live in one file.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from anthropic import (
    APIConnectionError,
    APIStatusError,
    AsyncAnthropic,
    RateLimitError,
)

from security import SpendTracker


MODEL = "claude-haiku-4-5"
INPUT_USD_PER_MTOK = 1.0
OUTPUT_USD_PER_MTOK = 5.0
PREFLIGHT_BUDGET_USD = 0.005
HISTORY_CAP = 20
API_TIMEOUT_SECONDS = 15.0

# User-facing fallbacks. All Taglish so the demo doesn't break voice on errors.
FALLBACK_SPEND_CAP = "Sandali lang po, busy ang system. Try again in a few minutes."
FALLBACK_CONNECTION = "Sandali lang po, may konting problema sa system. Try ulit po?"
FALLBACK_TIMEOUT = "Medyo mabagal po ang sagot. Pwede po bang i-resend yung message?"
FALLBACK_AI_BUSY = "Busy ang AI ngayon, please try again."
FALLBACK_GENERIC = "Hmm, may problema. Pakisubukan po ulit in a few seconds."

log = logging.getLogger("replyph.ai")

_HERE = Path(__file__).parent
_PROMPTS_DIR = _HERE / "prompts"
_BUSINESS_DATA: dict = json.loads(
    (_HERE / "data" / "sample_business.json").read_text(encoding="utf-8")
)
_BUYER_CHAT_TPL: str = (_PROMPTS_DIR / "buyer_chat.txt").read_text(encoding="utf-8")
_BRIEFING_TPL: str = (_PROMPTS_DIR / "briefing.txt").read_text(encoding="utf-8")
_SECRETARY_TPL: str = (_PROMPTS_DIR / "secretary.txt").read_text(encoding="utf-8")

_client: AsyncAnthropic | None = None


def _get_client() -> AsyncAnthropic:
    """Lazy singleton so the SDK isn't constructed at import time.

    Why lazy: `main.py` validates `ANTHROPIC_API_KEY` at boot. If we
    constructed the client at import, an unset key here would surface as
    a less helpful error than `_require_env`'s message.
    """
    global _client
    if _client is None:
        _client = AsyncAnthropic()
    return _client


def get_business_data() -> dict:
    """Expose the loaded business profile to `main.py`."""
    return _BUSINESS_DATA


def _render(template: str, variables: dict[str, str]) -> str:
    """Substitute `{key}` placeholders via str.replace.

    Why not str.format: the buyer-chat template gets the catalog JSON
    injected, which contains literal `{` and `}` characters that would
    raise on .format(). str.replace is dumb and safe.
    """
    out = template
    for key, value in variables.items():
        out = out.replace(key, value)
    return out


def _build_buyer_system() -> str:
    bd = _BUSINESS_DATA
    cod_info = (
        f"Available in {bd['shipping']['cod_areas']}"
        if bd["shipping"]["cod_available"]
        else "Not available"
    )
    return _render(
        _BUYER_CHAT_TPL,
        {
            "{business_name}": bd["business_name"],
            "{owner_name}": bd["owner_name"],
            "{location}": bd["location"],
            "{catalog_json}": json.dumps(bd["products"], ensure_ascii=False, indent=2),
            "{shipping_metro_manila}": bd["shipping"]["metro_manila"],
            "{shipping_provincial}": bd["shipping"]["provincial"],
            "{cod_info}": cod_info,
            "{payment_methods}": ", ".join(bd["payment_methods"]),
            "{return_policy}": bd["return_policy"],
        },
    )


def _truncate_chat_history(history: list[dict]) -> list[dict]:
    """Last HISTORY_CAP stored messages → Anthropic message format.

    Stored messages have a `timestamp` field that the API doesn't accept,
    so we project to {role, content} only.
    """
    tail = history[-HISTORY_CAP:]
    return [
        {"role": m["role"], "content": m["content"]}
        for m in tail
        if m.get("role") in ("user", "assistant")
    ]


def _format_log_for_owner(history: list[dict]) -> str:
    """Render the last HISTORY_CAP messages as a readable transcript.

    Used inside the briefing/secretary system prompts so the model sees
    something owner-friendly rather than raw JSON.
    """
    if not history:
        return "(No messages today.)"
    lines: list[str] = []
    for m in history[-HISTORY_CAP:]:
        role = m.get("role", "?")
        speaker = "Customer" if role == "user" else ("AI Reply" if role == "assistant" else role)
        lines.append(f"- {speaker}: {m.get('content', '')}")
    return "\n".join(lines)


def _cost_usd(input_tokens: int, output_tokens: int) -> float:
    return (
        input_tokens * INPUT_USD_PER_MTOK + output_tokens * OUTPUT_USD_PER_MTOK
    ) / 1_000_000


def _endpoint_from_label(label: str) -> str:
    """`chat:abc123de` → `chat`. `briefing` → `briefing`."""
    return label.split(":", 1)[0]


async def _call(
    system: str,
    messages: list[dict],
    max_tokens: int,
    temperature: float,
    tracker: SpendTracker,
    label: str,
) -> str:
    """Shared call path: preflight cap → API (with timeout) → record spend → log."""
    endpoint = _endpoint_from_label(label)

    if not tracker.can_spend(PREFLIGHT_BUDGET_USD):
        log.warning(
            "spend_cap_hit endpoint=%s today_spend=$%.5f cap=$%.2f",
            endpoint, tracker.get_today_spend(), tracker.daily_cap_usd,
            extra={
                "event": "spend_cap_hit",
                "endpoint": endpoint,
                "today_spend": round(tracker.get_today_spend(), 6),
                "cap_usd": tracker.daily_cap_usd,
            },
        )
        return FALLBACK_SPEND_CAP

    t0 = time.perf_counter()
    try:
        resp = await asyncio.wait_for(
            _get_client().messages.create(
                model=MODEL,
                system=system,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
            ),
            timeout=API_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        log.warning(
            "ai_timeout endpoint=%s timeout=%.1fs",
            endpoint, API_TIMEOUT_SECONDS,
            extra={"event": "ai_timeout", "endpoint": endpoint, "timeout_s": API_TIMEOUT_SECONDS},
        )
        return FALLBACK_TIMEOUT
    except RateLimitError:
        log.warning(
            "ai_rate_limited endpoint=%s",
            endpoint,
            extra={"event": "ai_rate_limited", "endpoint": endpoint},
        )
        return FALLBACK_AI_BUSY
    except APIConnectionError:
        log.exception(
            "ai_connection_error endpoint=%s",
            endpoint,
            extra={"event": "ai_connection_error", "endpoint": endpoint},
        )
        return FALLBACK_CONNECTION
    except APIStatusError as e:
        log.exception(
            "ai_status_error endpoint=%s status=%s",
            endpoint, e.status_code,
            extra={
                "event": "ai_status_error",
                "endpoint": endpoint,
                "status_code": e.status_code,
            },
        )
        return FALLBACK_GENERIC
    except Exception:
        log.exception(
            "ai_unexpected_error endpoint=%s",
            endpoint,
            extra={"event": "ai_unexpected_error", "endpoint": endpoint},
        )
        return FALLBACK_GENERIC

    dt = time.perf_counter() - t0
    in_tok = getattr(resp.usage, "input_tokens", 0)
    out_tok = getattr(resp.usage, "output_tokens", 0)
    cost = _cost_usd(in_tok, out_tok)
    try:
        tracker.record_spend(cost)
    except Exception:
        log.exception(
            "spend_record_failed endpoint=%s",
            endpoint,
            extra={"event": "spend_record_failed", "endpoint": endpoint},
        )

    log.info(
        "ai_call endpoint=%s tokens_in=%d tokens_out=%d cost=$%.5f duration=%dms",
        endpoint, in_tok, out_tok, cost, int(dt * 1000),
        extra={
            "event": "ai_call",
            "endpoint": endpoint,
            "tokens_in": in_tok,
            "tokens_out": out_tok,
            "cost_usd": round(cost, 6),
            "duration_ms": int(dt * 1000),
        },
    )

    if not resp.content:
        return FALLBACK_GENERIC
    first = resp.content[0]
    text = getattr(first, "text", None)
    return text if text else FALLBACK_GENERIC


async def generate_chat_reply(
    session_id: str,
    user_message: str,
    conversation_history: list[dict],
    tracker: SpendTracker,
) -> str:
    """Buyer-facing Taglish chat reply. Sees the full (capped) history."""
    msgs = _truncate_chat_history(conversation_history) + [
        {"role": "user", "content": user_message}
    ]
    return await _call(
        system=_build_buyer_system(),
        messages=msgs,
        max_tokens=400,
        temperature=0.7,
        tracker=tracker,
        label=f"chat:{session_id[:8]}",
    )


async def generate_briefing(
    conversation_history: list[dict], tracker: SpendTracker
) -> str:
    """Owner-facing daily briefing in Taglish."""
    bd = _BUSINESS_DATA
    system = _render(
        _BRIEFING_TPL,
        {
            "{business_name}": bd["business_name"],
            "{owner_name}": bd["owner_name"],
            "{conversation_log}": _format_log_for_owner(conversation_history),
        },
    )
    today_ph = datetime.now(ZoneInfo("Asia/Manila")).strftime("%B %d").replace(" 0", " ")
    user_msg = f"Generate today's briefing. Today's date in PH: {today_ph}."
    return await _call(
        system=system,
        messages=[{"role": "user", "content": user_msg}],
        max_tokens=300,
        temperature=0.3,
        tracker=tracker,
        label="briefing",
    )


async def answer_secretary_question(
    question: str, conversation_history: list[dict], tracker: SpendTracker
) -> str:
    """Owner-facing Q&A over today's conversation log."""
    bd = _BUSINESS_DATA
    system = _render(
        _SECRETARY_TPL,
        {
            "{business_name}": bd["business_name"],
            "{owner_name}": bd["owner_name"],
            "{conversation_log}": _format_log_for_owner(conversation_history),
            "{question}": question,
        },
    )
    return await _call(
        system=system,
        messages=[{"role": "user", "content": question}],
        max_tokens=200,
        temperature=0.3,
        tracker=tracker,
        label="secretary",
    )
