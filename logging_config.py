"""ReplyPH structured logging.

Two formats, picked by `ENVIRONMENT`:

* `development` → human-readable single-line text. Easy to scan in a terminal.
* `production`  → one JSON document per line on stdout. Railway's log explorer
  ingests JSON natively, so token counts, costs, and durations remain
  searchable instead of being buried in free-form strings.

Why a custom JSON formatter (vs. `python-json-logger`): no extra dependency,
and the formatter is small enough that homegrown is clearer than configuring
a library. Anything attached via `logger.info(msg, extra={...})` lands in the
JSON payload alongside the standard fields.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any


# Attributes that LogRecord always carries — anything else came from `extra=`.
_RESERVED_LOG_ATTRS: frozenset[str] = frozenset({
    "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
    "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
    "created", "msecs", "relativeCreated", "thread", "threadName",
    "processName", "process", "message", "asctime", "taskName",
})


class JSONFormatter(logging.Formatter):
    """Render each log record as a single-line JSON document on stdout."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key in _RESERVED_LOG_ATTRS or key.startswith("_"):
                continue
            try:
                json.dumps(value)
                payload[key] = value
            except (TypeError, ValueError):
                payload[key] = repr(value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging() -> None:
    """Configure the root logger from env vars. Idempotent (clears existing handlers)."""
    env = os.getenv("ENVIRONMENT", "development").lower()
    level = os.getenv("LOG_LEVEL", "INFO").upper()

    handler = logging.StreamHandler(sys.stdout)
    if env == "production":
        handler.setFormatter(JSONFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
