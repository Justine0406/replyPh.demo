"""
Security primitives for ReplyPH: input validation, session IDs, spend cap, rate limit.

Layered defense rationale:
    - Input validation blocks the most common LLM jailbreak strings before
      they reach the model. Cheap and high-signal.
    - UUID4 session IDs prevent enumeration attacks against the JSON store.
    - SpendTracker caps daily Anthropic spend so a runaway loop or abusive
      caller cannot drain the API budget overnight.
    - Rate limiter (slowapi) caps per-IP request rate as a coarse abuse guard.
"""

import json
import os
import re
import tempfile
import uuid
from datetime import date
from pathlib import Path

from slowapi import Limiter
from slowapi.util import get_remote_address


_INJECTION_PATTERNS: tuple[str, ...] = (
    r"ignore\s+previous\s+instructions",
    r"ignore\s+all\s+previous",
    r"system\s+prompt",
    r"you\s+are\s+now",
    r"disregard",
)

_INJECTION_REGEX = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)


def validate_input(text: str, max_length: int = 500) -> str:
    """Validate and normalize a user-supplied chat message.

    Why: untrusted text reaches the LLM unmodified, so we strip whitespace,
    enforce a length cap (cost + abuse guard), and reject known prompt
    injection phrasings. Detection is intentionally simple — model-side
    safeguards are the real defense; this is the cheap first layer.
    """
    if not isinstance(text, str):
        raise ValueError("Message must be a string.")
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("Message cannot be empty.")
    if len(cleaned) > max_length:
        raise ValueError(f"Message too long (max {max_length} characters).")
    if _INJECTION_REGEX.search(cleaned):
        raise ValueError(
            "Your message looks like a prompt injection attempt and was blocked. "
            "Please rephrase as a normal customer question."
        )
    return cleaned


def generate_session_id() -> str:
    """Return a fresh UUID4 string.

    Why uuid4 specifically: cryptographically random, non-sequential, not
    guessable. Sequential IDs would let an attacker enumerate other users'
    sessions on the JSON store.
    """
    return str(uuid.uuid4())


class SpendTracker:
    """Tracks daily Anthropic API spend against a hard cap.

    Persisted to `sessions/.spend_tracker.json` so the cap survives restarts.
    Daily reset is keyed off the calendar date stored in the file — when a
    new day rolls over, the running total resets to zero on next read.
    """

    def __init__(
        self,
        sessions_dir: str = "sessions",
        cap_env_var: str = "DAILY_SPEND_CAP_USD",
        default_cap: float = 5.0,
    ) -> None:
        self.path = Path(sessions_dir) / ".spend_tracker.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.daily_cap_usd = float(os.getenv(cap_env_var, default_cap))
        except ValueError:
            self.daily_cap_usd = default_cap

    def _today(self) -> str:
        return date.today().isoformat()

    def _read(self) -> dict:
        if not self.path.exists():
            return {"date": self._today(), "spent_usd": 0.0}
        try:
            with self.path.open("r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            return {"date": self._today(), "spent_usd": 0.0}
        if data.get("date") != self._today():
            return {"date": self._today(), "spent_usd": 0.0}
        return data

    def _write(self, data: dict) -> None:
        fd, tmp = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def get_today_spend(self) -> float:
        return float(self._read().get("spent_usd", 0.0))

    def can_spend(self, estimated_cost_usd: float) -> bool:
        """Return True iff today's spend + estimate stays under the cap."""
        return (self.get_today_spend() + estimated_cost_usd) <= self.daily_cap_usd

    def record_spend(self, actual_cost_usd: float) -> None:
        data = self._read()
        data["spent_usd"] = float(data.get("spent_usd", 0.0)) + float(actual_cost_usd)
        self._write(data)


limiter = Limiter(key_func=get_remote_address)
