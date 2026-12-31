# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for the cd requests git-wt writes for the shell integration."""

from pathlib import Path

import pytest

from git_wt.shell import (
    CD_FILE_ENV,
    COMPLETE_VAR,
    FUNCTIONS_FILE,
    LOADED_ENV,
    TEMP_DIR_MARK,
    claim_cd_file,
    completing,
    request_cd,
    suggest_integration,
)


def test_request_cd_without_integration(tmp_path: Path) -> None:
    """Without the variable nothing is written and the caller prints its hint."""
    assert request_cd(tmp_path) is False


def test_request_cd_writes_the_latest_path(cd_file: Path, tmp_path: Path) -> None:
    """The cd file holds exactly the most recent request."""
    claim_cd_file()
    assert request_cd(tmp_path / "a-longer-first-request")
    assert request_cd(tmp_path / "b")
    assert cd_file.read_text() == str(tmp_path / "b")


def test_request_cd_never_creates_the_file(
    tmp_path: Path,
    temp_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cd file that no longer exists counts as no integration and stays absent."""
    missing = temp_dir / "cd-gone"
    monkeypatch.setenv(CD_FILE_ENV, str(missing))
    claim_cd_file()
    assert request_cd(tmp_path) is False
    assert not missing.exists()


@pytest.mark.usefixtures("temp_dir")
def test_request_cd_writes_only_into_the_temp_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cd file outside git-wt's temp directory is left untouched."""
    elsewhere = tmp_path / "notes.txt"
    elsewhere.write_text("keep\n")
    monkeypatch.setenv(CD_FILE_ENV, str(elsewhere))
    claim_cd_file()
    assert request_cd(tmp_path) is False
    assert elsewhere.read_text() == "keep\n"


def test_functions_use_the_cd_file_variable() -> None:
    """The shell functions use git-wt's variable and leave a mark for its temp dir."""
    functions = FUNCTIONS_FILE.read_text(encoding="utf-8")
    assert f"{CD_FILE_ENV}=" in functions
    assert TEMP_DIR_MARK in functions


@pytest.mark.parametrize(
    ("login_shell", "zdotdir", "rc_file"),
    [
        ("/bin/zsh", None, "~/.zshrc"),
        ("/opt/homebrew/bin/bash", None, "~/.bashrc"),
        ("/bin/zsh", "~/.config/zsh", "~/.config/zsh/.zshrc"),
        ("/bin/bash", "~/.config/zsh", "~/.bashrc"),
    ],
)
def test_suggest_integration_prints_the_rc_file(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    login_shell: str,
    zdotdir: str | None,
    rc_file: str,
) -> None:
    """With no shell function, the login shell's rc file and line are printed."""
    monkeypatch.setenv("SHELL", login_shell)
    if zdotdir is not None:
        monkeypatch.setenv("ZDOTDIR", str(Path(zdotdir).expanduser()))
    claim_cd_file()
    request_cd(Path.home())
    suggest_integration()
    err = capsys.readouterr().err
    assert f"add this line to {rc_file}:" in err
    assert f'eval "$(git-wt shell-init {Path(login_shell).name})"' in err


@pytest.mark.parametrize(
    ("login_shell", "loaded", "asks"),
    [
        ("/usr/bin/fish", False, True),
        (None, False, True),
        ("/bin/zsh", True, True),
        ("/bin/zsh", False, False),
    ],
)
def test_suggest_integration_stays_quiet(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    login_shell: str | None,
    *,
    loaded: bool,
    asks: bool,
) -> None:
    """No hint for other shells, in a shell with the integration loaded, or no cd."""
    if login_shell is not None:
        monkeypatch.setenv("SHELL", login_shell)
    if loaded:
        monkeypatch.setenv(LOADED_ENV, "1")
    claim_cd_file()
    if asks:
        request_cd(Path.home())
    suggest_integration()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("value", "shell"),
    [("zsh_complete", "zsh"), ("bash_source", "bash"), ("", None), (None, None)],
)
def test_completing_reads_the_shell_from_the_request(
    monkeypatch: pytest.MonkeyPatch,
    value: str | None,
    shell: str | None,
) -> None:
    """A completion request states its shell; an unset or empty variable is a run."""
    if value is not None:
        monkeypatch.setenv(COMPLETE_VAR, value)
    assert completing() == shell
