# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt self update``."""

import shutil
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt import console
from git_wt.cli import cli
from git_wt.commands.self_cmd import update
from git_wt.errors import ExitCode
from tests.conftest import commit_files, git, push_files, write_script

FAKE_UV = """
echo "$*" >> "$FAKE_UV_LOG"
echo "$FAKE_UV_STDERR" >&2
[ -z "$FAKE_NEXT_VERSION" ] || echo "$FAKE_NEXT_VERSION" > "$FAKE_VERSION_FILE"
exit "${FAKE_UV_STATUS:-0}"
"""
FAKE_GIT_WT = """
echo "git-wt, version $(cat "$FAKE_VERSION_FILE")"
"""
OLD_VERSION = "0.2.1.dev1+gold"
NEW_VERSION = "0.2.1.dev2+gnew"
UPGRADE_ARGS = "tool upgrade git-wt --reinstall-package git-wt"


@pytest.fixture
def checkout(
    tmp_path: Path,
    origin: Path,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Make this run look like a uv tool install built from a clone of ``origin``."""
    clone = tmp_path / "checkout"
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    env = tmp_path / "tools" / "git-wt"
    env.mkdir(parents=True)
    (env / "uv-receipt.toml").write_text("")
    (env / "bin").mkdir()
    write_script(env / "bin" / "git-wt", FAKE_GIT_WT)
    write_script(bin_dir / "uv", FAKE_UV)
    version_file = tmp_path / "version"
    version_file.write_text(OLD_VERSION)
    monkeypatch.setenv("FAKE_VERSION_FILE", str(version_file))
    monkeypatch.setenv("FAKE_UV_LOG", str(tmp_path / "uv-calls"))
    monkeypatch.setattr(sys, "prefix", str(env))
    direct_url = {"url": clone.as_uri(), "dir_info": {"editable": False}}
    monkeypatch.setattr(update, "_direct_url", lambda: direct_url)
    return clone


def uv_calls(tmp_path: Path) -> list[str]:
    """Return the ``uv tool upgrade`` command lines the fake uv logged."""
    log = tmp_path / "uv-calls"
    return log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize("new_commit", [True, False], ids=["new-commit", "current"])
def test_update_pulls_then_reinstalls(
    runner: CliRunner,
    origin: Path,
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    new_commit: bool,
) -> None:
    """New commits are fast-forwarded in; the install is rebuilt either way."""
    if new_commit:
        push_files(origin, {"new.txt": "new\n"})
        monkeypatch.setenv("FAKE_NEXT_VERSION", NEW_VERSION)
    result = runner.invoke(cli, ["self", "update"])
    assert result.exit_code == ExitCode.OK, result.output
    assert uv_calls(checkout.parent) == [UPGRADE_ARGS]
    old = f"version {OLD_VERSION}"
    if new_commit:
        assert (checkout / "new.txt").is_file()
        new = f"version {NEW_VERSION}"
        assert f"Updated git-wt\n  was: {old}\n  now: {new}\n" in result.output
        assert "Open a new shell" in result.output
    else:
        assert f"git-wt is up to date ({old})" in result.output
        assert "Open a new shell" not in result.output


def test_update_refuses_outside_the_uv_tool_environment(
    runner: CliRunner,
    tmp_path: Path,
    origin: Path,
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A git-wt run from another environment changes nothing."""
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "elsewhere"))
    before = git(checkout, "rev-parse", "HEAD").strip()
    push_files(origin, {"new.txt": "new\n"})
    result = runner.invoke(cli, ["self", "update"])
    assert result.exit_code == ExitCode.FAILURE
    assert "uv tool install" in result.output
    assert git(checkout, "rev-parse", "HEAD").strip() == before
    assert uv_calls(tmp_path) == []


def test_update_needs_uv_before_it_pulls(
    runner: CliRunner,
    origin: Path,
    checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without uv on PATH the checkout is left as it was."""
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: None if name == "uv" else real_which(name),
    )
    before = git(checkout, "rev-parse", "HEAD").strip()
    push_files(origin, {"new.txt": "new\n"})
    result = runner.invoke(cli, ["self", "update"])
    assert result.exit_code == ExitCode.FAILURE
    assert "uv not found on PATH" in result.output
    assert git(checkout, "rev-parse", "HEAD").strip() == before


@pytest.mark.parametrize(
    "direct_url",
    [
        {},
        {"url": "git+https://example.com/git-wt.git", "vcs_info": {}},
        {"url": "https://example.com/git_wt.whl", "archive_info": {}},
    ],
    ids=["missing", "vcs", "archive"],
)
@pytest.mark.usefixtures("checkout")
def test_update_needs_a_local_checkout(
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    direct_url: dict[str, object],
) -> None:
    """An install without a local directory behind it is not updated."""
    monkeypatch.setattr(update, "_direct_url", lambda: direct_url)
    result = runner.invoke(cli, ["self", "update"])
    assert result.exit_code == ExitCode.FAILURE
    assert "not installed from a local checkout" in result.output
    assert uv_calls(tmp_path) == []


def test_update_reports_a_deleted_checkout(
    runner: CliRunner,
    tmp_path: Path,
    checkout: Path,
) -> None:
    """The error names the checkout that is gone."""
    checkout.rename(tmp_path / "moved")
    result = runner.invoke(cli, ["self", "update"])
    assert result.exit_code == ExitCode.FAILURE
    assert console.tilde_path(checkout) in result.output
    assert uv_calls(tmp_path) == []


def test_update_stops_when_the_checkout_cannot_fast_forward(
    runner: CliRunner,
    tmp_path: Path,
    origin: Path,
    checkout: Path,
) -> None:
    """A checkout with its own commits is left alone and the install is kept."""
    commit_files(checkout, {"local.txt": "local\n"})
    push_files(origin, {"remote.txt": "remote\n"})
    result = runner.invoke(cli, ["self", "update"])
    assert result.exit_code == ExitCode.GIT
    assert uv_calls(tmp_path) == []


@pytest.mark.usefixtures("checkout")
def test_update_reports_a_failed_reinstall(
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed uv call exits non-zero and shows its message."""
    monkeypatch.setenv("FAKE_UV_STATUS", "2")
    monkeypatch.setenv("FAKE_UV_STDERR", "no matching distribution")
    result = runner.invoke(cli, ["self", "update"])
    assert result.exit_code == ExitCode.FAILURE
    assert f"uv {UPGRADE_ARGS} failed (exit 2)" in result.output
    assert "no matching distribution" in result.output
