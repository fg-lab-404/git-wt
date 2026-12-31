# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for the daily log file and its levels."""

import logging
import signal
import subprocess
import sys
from collections.abc import Iterator
from datetime import date
from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt import cli as cli_module
from git_wt import console, log
from git_wt.cli import cli
from git_wt.errors import ExitCode
from git_wt.project import Project
from git_wt.shell import COMPLETE_VAR
from git_wt.tempdir import TEMP_DIR
from tests.conftest import make_config, write_config


@pytest.fixture(autouse=True)
def log_dir(temp_dir: Path) -> Iterator[Path]:
    """Send the log to a test temp dir; detach the handler and restore the level."""
    handlers = set(log.logger.handlers)
    level = log.logger.level
    yield temp_dir
    for handler in set(log.logger.handlers) - handlers:
        handler.close()
        log.logger.removeHandler(handler)
    log.logger.setLevel(level)


def read_log() -> str:
    """Return the contents of today's log file."""
    return log.log_path().read_text(encoding="utf-8")


@pytest.mark.parametrize("debug_env", ["", "1"])
def test_debug_env_sets_the_level(
    monkeypatch: pytest.MonkeyPatch,
    debug_env: str,
) -> None:
    """The file records INFO and above; GIT_WT_DEBUG=1 adds DEBUG lines."""
    monkeypatch.setenv(log.DEBUG_ENV, debug_env)
    log.setup()
    log.logger.debug("command detail")
    log.logger.info("progress step")
    text = read_log()
    assert "[INFO] progress step" in text
    assert ("[DEBUG] command detail" in text) == (debug_env == "1")


def test_console_diagnostics_use_their_level() -> None:
    """Notes log at INFO, warnings at WARNING, failures and errors at ERROR."""
    log.setup()
    console.note("a note")
    console.warn("a warning")
    console.fail("a failure")
    console.error("an error")
    text = read_log()
    assert "[INFO] a note" in text
    assert "[WARNING] a warning" in text
    assert "[ERROR] a failure" in text
    assert "[ERROR] an error" in text


@pytest.mark.usefixtures("in_main")
def test_add_logs_progress(
    project: Project,
    runner: CliRunner,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A successful add records its steps at INFO."""
    write_config(project, make_config(post_create=["true"]))
    caplog.set_level(logging.INFO, logger="git_wt")
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    info = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert any("for new branch u/test/feat from origin/HEAD" in m for m in info)
    assert "post_create [1/1] start: true" in info
    assert any(m.startswith("post_create [1/1] exit 0") for m in info)
    assert any(m.endswith("on branch u/test/feat") for m in info)


def test_url_credentials_are_masked() -> None:
    """A token in a clone URL never reaches the log file."""
    user, token = "x-access-token", "fake-token-value"
    log.setup()
    log.logger.info("cloning https://%s:%s@github.com/o/r.git", user, token)
    text = read_log()
    assert "fake-token-value" not in text
    assert "https://***@github.com/o/r.git" in text


def test_log_symlink_is_not_followed(tmp_path: Path) -> None:
    """A symlink planted at the log path is left alone and logging stays off."""
    victim = tmp_path / "victim.txt"
    victim.write_text("keep\n")
    TEMP_DIR.ensure()
    log.log_path().symlink_to(victim)
    log.setup()
    log.logger.info("x")
    assert victim.read_text() == "keep\n"


@pytest.fixture
def today(monkeypatch: pytest.MonkeyPatch) -> date:
    """Fix the log's date to 2026-03-15."""
    day = date(2026, 3, 15)
    monkeypatch.setattr(log, "_today", lambda: day)
    TEMP_DIR.ensure()
    return day


@pytest.mark.usefixtures("today")
def test_old_logs_are_pruned(log_dir: Path) -> None:
    """The day's first run deletes dated logs more than 14 days old and nothing else."""
    pruned = log_dir / "log-2026-02-28.txt"
    kept = [log_dir / n for n in ("log-2026-03-01.txt", "log-notes.txt", "lock-0")]
    for path in [pruned, *kept]:
        path.touch()
    log.setup()
    assert not pruned.exists()
    assert all(path.exists() for path in kept)


@pytest.mark.usefixtures("today")
def test_later_runs_of_the_day_skip_pruning(log_dir: Path) -> None:
    """Once today's log has content, setup leaves old logs alone."""
    old = log_dir / "log-2026-02-28.txt"
    old.touch()
    log.log_path().write_text("earlier run\n")
    log.setup()
    assert old.exists()


def test_child_processes_log_to_the_test_temp_dir() -> None:
    """A git-wt process a test starts writes its log to the test temp dir."""
    subprocess.run(
        [sys.executable, "-m", "git_wt", "--help"],
        check=True,
        capture_output=True,
    )
    assert "git-wt --help" in read_log()


def run_main(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    """Run the console-script entry point with ``args``, as the binary would."""
    monkeypatch.setattr(signal, "signal", lambda *_args: None)
    monkeypatch.setattr(sys, "argv", ["git-wt", *args])
    with pytest.raises(SystemExit):
        cli_module.main()


def test_each_run_logs_its_command_line(monkeypatch: pytest.MonkeyPatch) -> None:
    """A command run starts its log entry with the command line."""
    run_main(monkeypatch, "--version")
    assert "[INFO] git-wt --version (cwd=" in read_log()


@pytest.mark.parametrize("debug_env", ["", "1"])
def test_tab_completion_is_logged_only_when_debugging(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    debug_env: str,
) -> None:
    """Completion answers on stdout; only GIT_WT_DEBUG=1 records it in the log."""
    monkeypatch.setenv(log.DEBUG_ENV, debug_env)
    monkeypatch.setenv(COMPLETE_VAR, "bash_complete")
    monkeypatch.setenv("COMP_WORDS", "git-wt shell-init ")
    monkeypatch.setenv("COMP_CWORD", "2")
    run_main(monkeypatch)
    assert capsys.readouterr().out.split() == ["plain,bash", "plain,zsh"]
    if debug_env:
        assert "git-wt completing 'git-wt shell-init '" in read_log()
    else:
        assert not log.log_path().exists()
