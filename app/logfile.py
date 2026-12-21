"""Persistent log file (v0.14.2), next to the database so it survives redeploys.

Everything that goes to the container log (app messages, uvicorn's request
lines and errors) is also written to <LOG_DIR>/choremeleon.log. The file
rotates when it reaches LOG_MAX_BYTES (2 MB) or when the local day changes,
whichever comes first, keeping LOG_BACKUPS (10) old files:
choremeleon.log.1 (newest) ... choremeleon.log.10 (oldest).

LOG_DIR defaults to a "logs" folder beside the SQLite database (/app/data/logs
in the container); set LOG_DIR=off to disable the file.
"""
from __future__ import annotations

import logging
import os
from datetime import date
from logging.handlers import RotatingFileHandler
from pathlib import Path

LOG_NAME = "choremeleon.log"
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUPS = 10
_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class SizeOrDailyRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that also rolls over at the first record of a new day."""

    def __init__(self, filename: str, max_bytes: int, backup_count: int):
        super().__init__(filename, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8")
        path = Path(filename)
        # A file left from an earlier day (e.g. before a restart) counts as that day's.
        self._day = date.fromtimestamp(path.stat().st_mtime) if path.exists() and path.stat().st_size else date.today()

    def shouldRollover(self, record: logging.LogRecord) -> int:  # noqa: N802 - stdlib name
        if date.today() != self._day:
            return 1
        return super().shouldRollover(record)

    def doRollover(self) -> None:  # noqa: N802 - stdlib name
        super().doRollover()
        self._day = date.today()


def log_dir(db_path: str | None) -> Path | None:
    value = os.environ.get("LOG_DIR", "").strip()
    if value.lower() in ("off", "false", "none", "0"):
        return None
    if value:
        return Path(value)
    return Path(db_path).parent / "logs" if db_path else None


def setup(db_path: str | None) -> Path | None:
    """Attach the file handler to the app's and uvicorn's loggers (once)."""
    folder = log_dir(db_path)
    if folder is None:
        return None
    try:
        folder.mkdir(parents=True, exist_ok=True)
        handler = SizeOrDailyRotatingFileHandler(str(folder / LOG_NAME), LOG_MAX_BYTES, LOG_BACKUPS)
    except OSError as exc:
        logging.getLogger("summer").warning("log file disabled, can't write to %s: %s", folder, exc)
        return None
    handler.setFormatter(logging.Formatter(_FORMAT))
    # Root gets the app's "summer.*" loggers; uvicorn's loggers don't propagate to root.
    for name in ("", "uvicorn", "uvicorn.access"):
        logger = logging.getLogger(name)
        if not any(isinstance(h, SizeOrDailyRotatingFileHandler) for h in logger.handlers):
            logger.addHandler(handler)
    return folder / LOG_NAME
