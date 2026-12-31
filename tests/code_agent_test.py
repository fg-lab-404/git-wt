# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt code-agent enable/disable`` and the settings.local.json merge."""

import json
import shlex
import shutil
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from git_wt.cli import cli
from git_wt.commands.code_agent import binary_path
from git_wt.errors import ExitCode, GitWtError
from git_wt.project import Project
from tests.conftest import enable, mode

HOOK_TIMEOUT = 600
GROUP_READABLE = 0o640
FOREIGN = {"hooks": [{"type": "command", "command": "/path/to/other-tool create"}]}
PRE_TOOL_USE = [{"matcher": "Bash", "hooks": [{"type": "command", "command": "lint"}]}]

pytestmark = pytest.mark.usefixtures("in_main")


def read(path: Path) -> dict[str, object]:
    """Load a settings file."""
    data = json.loads(path.read_text())
    assert isinstance(data, dict)
    return {str(key): value for key, value in data.items()}


def dig(value: object, *keys: str | int) -> object:
    """Walk nested JSON objects/arrays by key or index."""
    for key in keys:
        if isinstance(key, int):
            assert isinstance(value, list)
            value = value[key]
        else:
            assert isinstance(value, dict)
            value = value[key]
    return value


def command_of(path: Path, event: str) -> str:
    """Return the first hook command registered for ``event``."""
    command = dig(read(path), "hooks", event, 0, "hooks", 0, "command")
    assert isinstance(command, str)
    return command


def timeout_of(path: Path, event: str) -> object:
    """Return the timeout of the first hook registered for ``event``."""
    return dig(read(path), "hooks", event, 0, "hooks", 0, "timeout")


def disable(runner: CliRunner) -> Result:
    """Run ``code-agent disable claude-code`` and check it succeeded."""
    result = runner.invoke(cli, ["code-agent", "disable", "claude-code"])
    assert result.exit_code == ExitCode.OK, result.output
    return result


def test_enable_creates_the_claude_dir(runner: CliRunner, project: Project) -> None:
    """Without main/.claude/, enable creates it for the settings file."""
    enable(runner)
    assert (project.main / ".claude" / "settings.local.json").is_file()


def fake_binary(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make ``directory/git-wt`` the running executable and return its path."""
    binary = directory / "git-wt"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text("")
    monkeypatch.setattr(sys, "argv", [str(binary)])
    return binary


def test_enable_creates_settings(
    runner: CliRunner,
    settings: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fresh settings file holds exactly the two hooks, with absolute commands."""
    binary = fake_binary(tmp_path / "bin", monkeypatch)
    result = runner.invoke(cli, ["code-agent", "enable", "claude-code"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "hooks installed in main/.claude/settings.local.json" in result.output
    data = read(settings)
    assert set(data) == {"hooks"}
    hooks = data["hooks"]
    assert isinstance(hooks, dict)
    assert set(hooks) == {"WorktreeCreate", "WorktreeRemove"}
    assert command_of(settings, "WorktreeCreate") == f"{binary} hook worktree-create"
    assert command_of(settings, "WorktreeRemove") == f"{binary} hook worktree-remove"
    assert timeout_of(settings, "WorktreeCreate") == HOOK_TIMEOUT
    assert timeout_of(settings, "WorktreeRemove") == HOOK_TIMEOUT
    assert settings.read_text().endswith("}\n")
    assert not settings.with_name("settings.local.json.tmp").exists()


def test_enable_use_path(runner: CliRunner, settings: Path) -> None:
    """``--use-path`` writes the bare command."""
    enable(runner)
    assert command_of(settings, "WorktreeCreate") == "git-wt hook worktree-create"
    assert command_of(settings, "WorktreeRemove") == "git-wt hook worktree-remove"


def test_enable_preserves_other_settings(runner: CliRunner, settings: Path) -> None:
    """Unrelated keys and other hook events survive the merge."""
    settings.write_text(
        json.dumps(
            {
                "permissions": {"allow": ["Bash(ls:*)"]},
                "hooks": {"PreToolUse": PRE_TOOL_USE},
            },
        ),
    )
    enable(runner)
    data = read(settings)
    assert data["permissions"] == {"allow": ["Bash(ls:*)"]}
    hooks = data["hooks"]
    assert isinstance(hooks, dict)
    assert hooks["PreToolUse"] == PRE_TOOL_USE
    assert set(hooks) == {"PreToolUse", "WorktreeCreate", "WorktreeRemove"}


def test_enable_is_idempotent(runner: CliRunner, settings: Path) -> None:
    """A second enable changes nothing and says so."""
    enable(runner)
    before = settings.read_text()
    assert "already installed" in enable(runner).output
    assert settings.read_text() == before


def test_enable_refuses_foreign_hook(runner: CliRunner, settings: Path) -> None:
    """Another tool's WorktreeCreate hook is never overwritten."""
    settings.write_text(json.dumps({"hooks": {"WorktreeCreate": [FOREIGN]}}))
    before = settings.read_text()
    result = runner.invoke(cli, ["code-agent", "enable", "claude-code"])
    assert result.exit_code == ExitCode.FAILURE
    assert "Existing WorktreeCreate hook found:" in result.output
    assert "command: /path/to/other-tool create" in result.output
    assert "Refusing to overwrite" in result.output
    assert settings.read_text() == before


@pytest.mark.parametrize("raw", [b"{not json", b"\xff"])
def test_enable_unreadable_settings(
    runner: CliRunner,
    settings: Path,
    raw: bytes,
) -> None:
    """Settings that are not JSON, or not UTF-8, are a config error, not clobbered."""
    settings.write_bytes(raw)
    result = runner.invoke(cli, ["code-agent", "enable", "claude-code"])
    assert result.exit_code == ExitCode.CONFIG
    assert "cannot read settings" in result.output
    assert settings.read_bytes() == raw


def test_disable_removes_only_ours(runner: CliRunner, settings: Path) -> None:
    """Third-party entries in the same arrays and other events stay."""
    enable(runner)
    data = read(settings)
    hooks = data["hooks"]
    assert isinstance(hooks, dict)
    groups = hooks["WorktreeRemove"]
    assert isinstance(groups, list)
    groups.insert(0, FOREIGN)
    hooks["PreToolUse"] = PRE_TOOL_USE
    data["permissions"] = {"allow": []}
    settings.write_text(json.dumps(data))
    assert "hooks removed" in disable(runner).output
    after = read(settings)
    assert after["permissions"] == {"allow": []}
    assert after["hooks"] == {"PreToolUse": PRE_TOOL_USE, "WorktreeRemove": [FOREIGN]}


def test_disable_removes_ungrouped_entries(runner: CliRunner, settings: Path) -> None:
    """An entry of ours listed directly under its event, outside a group, goes too."""
    bare = {"type": "command", "command": "git-wt hook worktree-create"}
    settings.write_text(json.dumps({"hooks": {"WorktreeCreate": [bare]}}))
    assert "hooks removed" in disable(runner).output
    assert read(settings) == {}


def test_disable_drops_empty_hooks_object(runner: CliRunner, settings: Path) -> None:
    """When only our hooks existed, the hooks object goes but the file stays."""
    settings.write_text(json.dumps({"permissions": {"allow": []}}))
    enable(runner)
    disable(runner)
    assert read(settings) == {"permissions": {"allow": []}}


def test_disable_is_idempotent(runner: CliRunner, settings: Path) -> None:
    """With nothing installed, disable is a no-op that exits 0."""
    assert "nothing to remove" in disable(runner).output
    assert not settings.exists()
    settings.write_text(json.dumps({"hooks": {"PreToolUse": PRE_TOOL_USE}}))
    before = settings.read_text()
    disable(runner)
    assert settings.read_text() == before


@pytest.mark.parametrize(
    "args",
    [["enable"], ["disable"], ["enable", "no-such-agent"], ["disable", "codex"]],
)
def test_agent_name_is_required_and_known(runner: CliRunner, args: list[str]) -> None:
    """Both enable and disable take exactly one known agent name."""
    result = runner.invoke(cli, ["code-agent", *args])
    assert result.exit_code == ExitCode.USAGE


@pytest.mark.usefixtures("settings")
def test_enable_notes_worktreeinclude(runner: CliRunner, project: Project) -> None:
    """A .worktreeinclude in main/ gets the migration note after the install line."""
    (project.main / ".worktreeinclude").write_text(".env\n")
    output = enable(runner).output
    installed = output.index("hooks installed")
    note = output.index("Note: .worktreeinclude is not processed")
    assert installed < note


@pytest.mark.usefixtures("settings")
def test_enable_notes_worktreeinclude_with_a_symlinked_root_config(
    runner: CliRunner,
    project: Project,
    tmp_path: Path,
) -> None:
    """The .worktreeinclude note mentions the root config without validating it."""
    (project.main / ".worktreeinclude").write_text(".env\n")
    target = tmp_path / "elsewhere.toml"
    project.local_config_path.rename(target)
    project.local_config_path.symlink_to(target)
    assert "Note: .worktreeinclude is not processed" in enable(runner).output


def test_binary_path_prefers_argv0(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When running as the console script, argv[0] is the binary."""
    fake = fake_binary(tmp_path / "bin", monkeypatch)
    assert binary_path() == fake.absolute()


def test_enable_quotes_a_path_with_spaces(
    runner: CliRunner,
    settings: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The binary path is shell-quoted and still recognized as git-wt's own."""
    binary = fake_binary(tmp_path / "My Tools", monkeypatch)
    result = runner.invoke(cli, ["code-agent", "enable", "claude-code"])
    assert result.exit_code == ExitCode.OK, result.output
    command = command_of(settings, "WorktreeCreate")
    assert shlex.split(command) == [str(binary), "hook", "worktree-create"]
    again = runner.invoke(cli, ["code-agent", "enable", "claude-code"])
    assert "already installed" in again.output
    disable(runner)
    assert "WorktreeCreate" not in settings.read_text()


def test_enable_rewrites_a_stale_command(runner: CliRunner, settings: Path) -> None:
    """A git-wt hook pointing at an old install is replaced on the next enable."""
    stale = "/old/Cellar/git-wt/0.1.0/bin/git-wt hook worktree-create"
    hook = {"type": "command", "command": stale, "timeout": 60}
    data = {"hooks": {"WorktreeCreate": [{"hooks": [hook]}]}}
    settings.write_text(json.dumps(data))
    enable(runner)
    assert command_of(settings, "WorktreeCreate") == "git-wt hook worktree-create"
    assert timeout_of(settings, "WorktreeCreate") == HOOK_TIMEOUT


def test_enable_keeps_the_settings_file_mode(runner: CliRunner, settings: Path) -> None:
    """Rewriting the settings file keeps its permissions."""
    settings.write_text("{}")
    settings.chmod(GROUP_READABLE)
    enable(runner)
    assert mode(settings) == GROUP_READABLE


def test_enable_writes_through_a_symlinked_settings_file(
    runner: CliRunner,
    settings: Path,
    tmp_path: Path,
) -> None:
    """A symlinked settings file stays a symlink; its target gets the hooks."""
    real = tmp_path / "real-settings.json"
    real.write_text("{}")
    settings.symlink_to(real)
    enable(runner)
    assert settings.is_symlink()
    assert "WorktreeCreate" in real.read_text()


def test_binary_path_requires_git_wt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Without a git-wt executable there is no command to write."""
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "python")])
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(GitWtError, match="not on PATH"):
        binary_path()


def test_enable_ignores_a_planted_temp_symlink(
    runner: CliRunner,
    settings: Path,
    tmp_path: Path,
) -> None:
    """A symlink next to the settings file is not written through."""
    victim = tmp_path / "victim"
    victim.write_text("keep\n")
    settings.with_name(f"{settings.name}.tmp").symlink_to(victim)
    enable(runner)
    assert victim.read_text() == "keep\n"
    assert not settings.is_symlink()
