# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for subprocess execution."""

import os
import sys
import time
from pathlib import Path

import pytest

from git_wt import proc
from git_wt.errors import GitWtError

SLEEP_SECONDS = 5


def test_run_kills_a_child_past_its_timeout(tmp_path: Path) -> None:
    """A child still running at the timeout is killed and reported as an error."""
    started = time.monotonic()
    with pytest.raises(GitWtError, match=r"^sleep did not answer within 0\.1s$"):
        proc.run(["sleep", str(SLEEP_SECONDS)], cwd=tmp_path, timeout=0.1)
    assert time.monotonic() - started < SLEEP_SECONDS


# Writes whether the child leads its own process group, then its own session.
LEADER = (
    "import os, sys; "
    "print(os.getpgid(0) == os.getpid(), os.getsid(0) == os.getpid(), "
    "file=open(sys.argv[1], 'w'))"
)


@pytest.mark.parametrize(
    ("detach", "seen"),
    [(False, "True False"), (True, "True True")],
)
def test_stream_runs_the_child_in_its_own_group(
    tmp_path: Path,
    *,
    detach: bool,
    seen: str,
) -> None:
    """A streamed child leads its own process group; detached, its own session too."""
    out = tmp_path / "leader"
    argv = [sys.executable, "-c", LEADER, str(out)]
    assert proc.stream(argv, cwd=tmp_path, env=os.environ, detach=detach) == 0
    assert out.read_text().strip() == seen
