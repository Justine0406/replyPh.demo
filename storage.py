"""
Storage adapter pattern for ReplyPH session persistence.

Why this pattern:
    Phase 1 of the demo persists sessions to local JSON files (zero infra,
    fast to iterate). Phase 2 will migrate to Supabase. By coding every
    call site against the abstract `StorageAdapter` interface, the swap
    becomes a one-line change in `main.py` (instantiate `SupabaseStorageAdapter`
    instead of `JSONStorageAdapter`) — no rewriting of business logic.

    The interface is intentionally narrow: only the operations the chat
    flow actually needs. Adding a new backend means implementing exactly
    these six methods and nothing else.
"""

import json
import os
import tempfile
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from pathlib import Path


class StorageAdapter(ABC):
    """Abstract base for any session storage backend.

    All methods MUST be implemented by concrete adapters. Concrete adapters
    are responsible for their own atomicity and consistency guarantees.
    """

    @abstractmethod
    def create_session(self, session_id: str, business_data: dict) -> None:
        """Create a new empty session record keyed by `session_id`."""
        ...

    @abstractmethod
    def get_session(self, session_id: str) -> dict | None:
        """Return the full session record, or None if not found."""
        ...

    @abstractmethod
    def append_message(self, session_id: str, role: str, content: str) -> None:
        """Append one message to the session's message log."""
        ...

    @abstractmethod
    def get_messages(self, session_id: str) -> list[dict]:
        """Return the ordered list of messages for the session."""
        ...

    @abstractmethod
    def session_exists(self, session_id: str) -> bool:
        """Return True iff a session with this ID exists."""
        ...

    @abstractmethod
    def cleanup_expired_sessions(self, max_age_hours: int = 1) -> int:
        """Delete sessions older than `max_age_hours`. Return count deleted."""
        ...

    @abstractmethod
    def count_active_sessions(self) -> int:
        """Return the number of session records currently in storage."""
        ...


class JSONStorageAdapter(StorageAdapter):
    """File-backed adapter: one JSON file per session under `sessions/`.

    Writes are atomic (temp file + os.replace) so a crash mid-write cannot
    corrupt an existing session file. This matters because the rate-limited
    chat endpoint may write under load.
    """

    def __init__(self, sessions_dir: str = "sessions") -> None:
        self.sessions_dir = Path(sessions_dir)
        self.sessions_dir.mkdir(parents=True, exist_ok=True)

    def _path(self, session_id: str) -> Path:
        return self.sessions_dir / f"{session_id}.json"

    def _atomic_write(self, path: Path, data: dict) -> None:
        """Write JSON atomically: temp file in same dir, then os.replace.

        Same-directory temp file is required so os.replace stays atomic on
        POSIX (cross-filesystem renames are not).
        """
        fd, tmp_path = tempfile.mkstemp(
            prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def create_session(self, session_id: str, business_data: dict) -> None:
        record = {
            "session_id": session_id,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "business_data": business_data,
            "messages": [],
        }
        self._atomic_write(self._path(session_id), record)

    def get_session(self, session_id: str) -> dict | None:
        path = self._path(session_id)
        if not path.exists():
            return None
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)

    def append_message(self, session_id: str, role: str, content: str) -> None:
        record = self.get_session(session_id)
        if record is None:
            raise FileNotFoundError(f"Session {session_id} not found")
        record["messages"].append({
            "role": role,
            "content": content,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        self._atomic_write(self._path(session_id), record)

    def get_messages(self, session_id: str) -> list[dict]:
        record = self.get_session(session_id)
        if record is None:
            return []
        return record.get("messages", [])

    def session_exists(self, session_id: str) -> bool:
        return self._path(session_id).exists()

    def cleanup_expired_sessions(self, max_age_hours: int = 1) -> int:
        """Walk `sessions/` and delete files whose `created_at` is too old.

        Files that fail to parse are left alone — better to leak one bad
        file than to nuke unrelated data due to a parser hiccup.
        """
        cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
        deleted = 0
        for path in self.sessions_dir.glob("*.json"):
            try:
                with path.open("r", encoding="utf-8") as f:
                    record = json.load(f)
                created_at = datetime.fromisoformat(record["created_at"])
                if created_at < cutoff:
                    path.unlink()
                    deleted += 1
            except (json.JSONDecodeError, KeyError, ValueError, OSError):
                continue
        return deleted

    def count_active_sessions(self) -> int:
        """Count session JSON files, ignoring hidden files like `.spend_tracker.json`."""
        return sum(
            1
            for p in self.sessions_dir.glob("*.json")
            if not p.name.startswith(".")
        )
