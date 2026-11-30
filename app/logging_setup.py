"""Log files in ANALYZER_LOG_DIR (default <app folder>/logs), one pair per day:

    out-YYYY-MM-DD.log     everything (INFO and up): startup, every request, every analysis
    error-YYYY-MM-DD.log   warnings and errors only, with the stack trace of unexpected errors

Files older than ANALYZER_LOG_KEEP_DAYS (default 30) are deleted. The console still gets the same lines,
so NSSM's stdout / stderr files are optional. Also makes the data and log folders on startup.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from datetime import date, datetime
from pathlib import Path

from app import settings

FORMAT = "%(asctime)s %(levelname)-7s [%(name)s] %(message)s"
_installed = False


class DailyFileHandler(logging.Handler):
    """Writes to <folder>/<prefix>-<YYYY-MM-DD>.log and moves to a new file when the day changes."""

    def __init__(self, folder: Path, prefix: str, keep_days: int, level: int):
        super().__init__(level)
        self.folder, self.prefix, self.keep_days = folder, prefix, keep_days
        self._day: date | None = None
        self._stream = None
        self._lock2 = threading.Lock()
        self.setFormatter(logging.Formatter(FORMAT))

    def _open(self, day: date) -> None:
        if self._stream is not None:
            self._stream.close()
        self._stream = open(self.folder / f"{self.prefix}-{day.isoformat()}.log", "a", encoding="utf-8")
        self._day = day
        self._cleanup()

    def _cleanup(self) -> None:
        if self.keep_days <= 0:
            return
        limit = time.time() - self.keep_days * 86400
        for path in self.folder.glob(f"{self.prefix}-*.log"):
            try:
                if path.stat().st_mtime < limit:
                    path.unlink()
            except OSError:
                pass

    def emit(self, record: logging.LogRecord) -> None:
        try:
            line = self.format(record)
            with self._lock2:
                today = datetime.now().date()
                if today != self._day:
                    self._open(today)
                self._stream.write(line + "\n")
                self._stream.flush()
        except Exception:  # noqa: BLE001 - logging must never break a request
            self.handleError(record)

    def close(self) -> None:
        with self._lock2:
            if self._stream is not None:
                self._stream.close()
                self._stream = None
        super().close()


def install() -> None:
    """Call once at startup (app.main does). Safe to call again."""
    global _installed
    if _installed:
        return
    for folder in (settings.DATA_DIR, settings.JOBS_DIR, settings.LOG_DIR):
        folder.mkdir(parents=True, exist_ok=True)
    out = DailyFileHandler(settings.LOG_DIR, "out", settings.LOG_KEEP_DAYS, logging.INFO)
    err = DailyFileHandler(settings.LOG_DIR, "error", settings.LOG_KEEP_DAYS, logging.WARNING)
    level = getattr(logging, settings.LOG_LEVEL, logging.INFO)

    root = logging.getLogger()
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers):
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter(FORMAT))
        root.addHandler(console)
    root.setLevel(level)
    # uvicorn's own loggers do not pass their lines up to the root logger: give them the files too
    for name in ("", "uvicorn", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.addHandler(out)
        logger.addHandler(err)
    logging.getLogger("draw_analyzer").setLevel(level)
    _installed = True
    logging.getLogger("draw_analyzer").info(
        "Draw Analyzer starting: pid=%s data=%s logs=%s workers=%s parallel_runs=%s database=%s auth=%s",
        os.getpid(), settings.DATA_DIR, settings.LOG_DIR, settings.WORKERS or "auto", settings.MAX_PARALLEL_RUNS,
        "set" if settings.LOTTO_DATABASE_URL else "not set", "disabled" if settings.AUTH_DISABLED else "jwt")
