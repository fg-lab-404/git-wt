# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""File logging: one append-only file per day in git-wt's temp directory."""

import contextlib
import logging
import os
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TextIO, override

from git_wt.tempdir import TEMP_DIR

DEBUG_ENV = "GIT_WT_DEBUG"
LOG_RETENTION = timedelta(days=14)
URL_USERINFO = re.compile(r"://[^/@\s]+@")

logger = logging.getLogger("git_wt")
logger.addHandler(logging.NullHandler())


class _Formatter(logging.Formatter):
    """``YYYY-MM-DD HH:MM:SS.mmm+ZZZZ [LEVEL] message``."""

    @override
    def format(self, record: logging.LogRecord) -> str:
        """Render one record."""
        moment = datetime.fromtimestamp(record.created, tz=UTC).astimezone()
        stamp = f"{moment:%Y-%m-%d %H:%M:%S}.{record.msecs:03.0f}{moment:%z}"
        message = URL_USERINFO.sub("://***@", record.getMessage())
        return f"{stamp} [{record.levelname}] {message}"


class _FileHandler(logging.StreamHandler[TextIO]):
    """A handler that owns, and closes, the file it writes to."""

    @override
    def close(self) -> None:
        """Close the file, then the handler."""
        try:
            self.stream.close()
        finally:
            super().close()


def _today() -> date:
    """Return the local date."""
    return datetime.now(tz=UTC).astimezone().date()


def log_path() -> Path:
    """Return today's log file, ``log-<YYYY-MM-DD>.txt`` in git-wt's temp directory."""
    return TEMP_DIR.path / f"log-{_today():%Y-%m-%d}.txt"


def _prune_logs() -> None:
    """Delete the log files dated more than ``LOG_RETENTION`` before today."""
    cutoff = _today() - LOG_RETENTION
    for path in TEMP_DIR.path.glob("log-*.txt"):
        with contextlib.suppress(ValueError, OSError):
            if date.fromisoformat(path.stem.removeprefix("log-")) < cutoff:
                path.unlink()


def _prune_logs_if_new(stream: TextIO) -> None:
    """Prune old logs when ``stream`` is still empty, which is the day's first run."""
    if os.fstat(stream.fileno()).st_size == 0:
        _prune_logs()


def debugging() -> bool:
    """Return whether ``GIT_WT_DEBUG=1`` asks for DEBUG lines."""
    return os.environ.get(DEBUG_ENV) == "1"


def setup() -> None:
    """Attach the daily log file at INFO, or at DEBUG when ``GIT_WT_DEBUG=1``.

    Logging stays off when the file cannot be opened. Credentials in URLs are masked.
    The first run of each day, the one that creates its log file, prunes old logs.
    """
    try:
        stream = TEMP_DIR.open(log_path().name)
    except OSError:
        return
    _prune_logs_if_new(stream)
    handler = _FileHandler(stream)
    handler.setFormatter(_Formatter())
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG if debugging() else logging.INFO)
