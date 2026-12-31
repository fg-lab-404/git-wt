# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for how git-wt shows paths."""

from pathlib import Path

import pytest

from git_wt import console


@pytest.mark.parametrize(
    ("rel", "shown"),
    [
        ("home/app", "~/app"),
        ("home/My Drive/app", "~/'My Drive/app'"),
        ("My Drive", "'{root}/My Drive'"),
    ],
)
def test_shell_path_is_ready_to_paste(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rel: str,
    shown: str,
) -> None:
    """Home becomes ``~`` and the rest is quoted for a shell."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert console.shell_path(tmp_path / rel) == shown.format(root=tmp_path)


URL = "https://github.com/o/r/pull/4"


def test_hyperlink_only_on_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Text becomes an OSC 8 link on a terminal, and stays plain elsewhere."""
    monkeypatch.setattr(console, "stdout_is_terminal", lambda: False)
    assert console.hyperlink("#4", URL) == "#4"
    monkeypatch.setattr(console, "stdout_is_terminal", lambda: True)
    assert console.hyperlink("#4", URL) == f"\x1b]8;;{URL}\x1b\\#4\x1b]8;;\x1b\\"


@pytest.mark.parametrize("url", ["", "https://x/\x1b"])
def test_hyperlink_needs_a_printable_url(
    monkeypatch: pytest.MonkeyPatch,
    url: str,
) -> None:
    """An empty URL, or one with control characters, leaves the text plain."""
    monkeypatch.setattr(console, "stdout_is_terminal", lambda: True)
    assert console.hyperlink("#4", url) == "#4"


def test_align_columns_for_display_has_no_trailing_spaces() -> None:
    """Every column is as wide as its widest cell; lines end at their last text."""
    rows = [("a", "bb", ""), ("ccc", "d", "e")]
    assert console.align_columns_for_display(rows) == ["a      bb", "ccc    d     e"]
