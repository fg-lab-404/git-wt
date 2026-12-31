# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Subprocess execution. Child output never reaches git-wt's stdout."""

import contextlib
import os
import shlex
import shutil
import signal
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from git_wt.errors import GitWtError
from git_wt.log import logger

STDERR_FD = 2
STOP_GRACE_SECONDS = 2.0
# Held back while git-wt cleans up after a failure; children inherit the mask.
DEFERRED_SIGNALS = frozenset({signal.SIGINT, signal.SIGTERM, signal.SIGHUP})


def executable(name: str, missing: str) -> str:
    """Return the path of ``name`` on PATH; raise ``GitWtError(missing)`` without it."""
    found = shutil.which(name)
    if found is None:
        raise GitWtError(missing)
    return found


@dataclass(frozen=True)
class ProcessResult:
    """Outcome of a completed subprocess."""

    returncode: int
    stdout: str
    stderr: str


def failure(command: str, result: ProcessResult) -> str:
    """Return ``<command> failed (exit N)``, then its stderr when there is any."""
    msg = f"{command} failed (exit {result.returncode})"
    detail = result.stderr.strip()
    return f"{msg}:\n{detail}" if detail else msg


def run(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    stream_stderr: bool = False,
    timeout: float | None = None,
) -> ProcessResult:
    """Run ``argv``; capture stdout, and stderr unless ``stream_stderr``.

    A child still running after ``timeout`` seconds is killed, and ``GitWtError``
    is raised; the log gets the full command line.
    """
    logger.debug("run: %s (cwd=%s)", shlex.join(argv), cwd)
    try:
        completed = subprocess.run(  # noqa: S603
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=None if stream_stderr else subprocess.PIPE,
            text=True,
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        logger.info("timed out after %.1fs: %s", timeout, shlex.join(argv))
        msg = f"{Path(argv[0]).name} did not answer within {timeout:.3g}s"
        raise GitWtError(msg) from exc
    logger.debug("exit %s: %s", completed.returncode, shlex.join(argv))
    return ProcessResult(completed.returncode, completed.stdout, completed.stderr or "")


def stream(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    detach: bool = False,
) -> int:
    """Run ``argv`` with its stdout and stderr on git-wt's stderr; return its status.

    The child writes to file descriptor 2 directly and runs in its own process
    group, which is stopped as a whole when git-wt is interrupted while waiting.
    With ``detach``, it also runs in its own session, without the terminal, so a
    prompt it shows fails at once.
    """
    logger.debug("stream: %s (cwd=%s)", shlex.join(argv), cwd)
    with subprocess.Popen(  # noqa: S603
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=STDERR_FD,
        stderr=subprocess.STDOUT,
        process_group=None if detach else 0,
        start_new_session=detach,
    ) as child:
        try:
            returncode = child.wait()
        except BaseException:
            _stop_group(child)
            raise
    logger.debug("exit %s: %s", returncode, shlex.join(argv))
    return returncode


def _stop_group(child: subprocess.Popen[bytes]) -> None:
    """SIGTERM ``child``'s process group, then SIGKILL what outlives the grace."""
    deadline = time.monotonic() + STOP_GRACE_SECONDS
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(child.pid, signal.SIGTERM)
        while time.monotonic() < deadline:
            child.poll()
            os.killpg(child.pid, 0)
            time.sleep(0.05)
        os.killpg(child.pid, signal.SIGKILL)
