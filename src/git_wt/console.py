# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Console output. Every user-facing line goes through this module.

Notes, warnings, failures, and errors are also written to the log at INFO, WARNING,
and ERROR.
"""

import contextlib
import os
import shlex
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

import click

from git_wt.log import logger

CHECK = "✓"
CROSS = "✗"
PENDING = "●"
STEP = "▸"
ARROW = "→"
WARNING = "⚠"
COLUMN_GAP = "    "
_SHORT_SHA = 7


def echo(message: str = "", *, err: bool = False) -> None:
    """Print ``message`` to stdout, or to stderr when ``err``."""
    try:
        click.echo(message, err=err)
    # Closed pipe or hung-up terminal -> that stream goes to /dev/null from now on.
    except OSError as exc:
        logger.warning("lost output to %s: %s", "stderr" if err else "stdout", exc)
        _discard(sys.stderr if err else sys.stdout)


def _discard(stream: TextIO) -> None:
    with contextlib.suppress(OSError, ValueError):
        fd = stream.fileno()
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, fd)
        finally:
            os.close(devnull)


def ok(message: str) -> None:
    """Print a success line."""
    echo(f"{CHECK} {message}")


def fail(message: str) -> None:
    """Print a failure line to stderr and log it at ERROR."""
    logger.error(message)
    echo(f"{CROSS} {message}", err=True)


def warn(message: str) -> None:
    """Print a warning line to stderr and log it at WARNING."""
    logger.warning(message)
    echo(f"{WARNING} {message}", err=True)


def note(message: str) -> None:
    """Print an informational note to stderr and log it at INFO."""
    logger.info(message)
    echo(f"Note: {message}", err=True)


def error(message: str) -> None:
    """Print an error line to stderr and log it at ERROR."""
    logger.error(message)
    echo(f"Error: {message}", err=True)


def confirm(question: str) -> bool:
    """Ask ``question``, defaulting to no; print ``Cancelled.`` on no."""
    if click.confirm(question, default=False):
        return True
    logger.info("cancelled at the prompt: %s", question)
    echo("Cancelled.")
    return False


def ask(question: str) -> bool:
    """Ask the yes-or-no ``question``, defaulting to no."""
    answer = click.confirm(question, default=False)
    logger.info("asked %r: %s", question, "yes" if answer else "no")
    return answer


def stdin_is_terminal() -> bool:
    """Return whether stdin is a terminal."""
    try:
        return bool(sys.stdin.isatty())
    except (AttributeError, ValueError):
        return False


def stdout_is_terminal() -> bool:
    """Return whether stdout is a terminal."""
    try:
        return bool(sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


def short_sha(commit: str) -> str:
    """Return the first 7 characters of ``commit``."""
    return commit[:_SHORT_SHA]


def hyperlink(text: str, url: str) -> str:
    """Render ``text`` as a terminal hyperlink to ``url`` when stdout is a terminal."""
    if not url or not url.isprintable() or not stdout_is_terminal():
        return text
    return f"\033]8;;{url}\033\\{text}\033]8;;\033\\"


def tilde_path(path: Path) -> str:
    """Render ``path`` with the home directory abbreviated to ``~``."""
    try:
        return f"~/{path.relative_to(Path.home())}"
    except (ValueError, RuntimeError):
        return str(path)


def shell_path(path: Path) -> str:
    """Render ``path`` as ``tilde_path`` does, quoted for pasting into a shell."""
    shown = tilde_path(path)
    if shown.startswith("~/"):
        return f"~/{shlex.quote(shown.removeprefix('~/'))}"
    return shlex.quote(shown)


def align_columns_for_display(rows: Sequence[Sequence[str]]) -> list[str]:
    """Line up the cells of ``rows`` in columns, with no trailing spaces."""
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    return [
        COLUMN_GAP.join(
            cell.ljust(width) for cell, width in zip(row, widths, strict=True)
        ).rstrip()
        for row in rows
    ]
