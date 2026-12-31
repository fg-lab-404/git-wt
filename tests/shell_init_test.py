# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt shell-init`` and its shell functions, run in real shells."""

import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt.cli import cli
from git_wt.errors import ExitCode
from git_wt.project import Project
from git_wt.shell import CD_FILE_ENV, COMPLETE_VAR, TEMP_DIR_MARK
from git_wt.tempdir import DIR_MODE, TEMP_DIR
from tests.conftest import make_worktree, mode, same_path, write_script

BIN_DIR = Path(sys.executable).parent
GIT_WT = BIN_DIR / "git-wt"
SHELL_FLAGS: dict[str, tuple[str, ...]] = {
    "bash": ("--norc", "--noprofile"),
    "zsh": ("-f",),
}
BOTH_SHELLS = pytest.mark.parametrize("shell", sorted(SHELL_FLAGS))
EVERY_BASH = pytest.mark.parametrize(
    "bash",
    sorted(
        {
            str(Path(found).resolve())
            for found in ("/bin/bash", shutil.which("bash"))
            if found is not None and Path(found).is_file()
        },
    ),
)
GIT_CORE = Path("/Library/Developer/CommandLineTools/usr/share/git-core")


def _first_file(*paths: Path) -> Path | None:
    """Return the first of ``paths`` that is a file."""
    return next((path for path in paths if path.is_file()), None)


GIT_COMPLETION_BASH = _first_file(
    Path("/usr/share/bash-completion/completions/git"),
    Path("/etc/bash_completion.d/git"),
    GIT_CORE / "git-completion.bash",
    Path("/opt/homebrew/etc/bash_completion.d/git-completion.bash"),
)
GIT_COMPLETION_ZSH = _first_file(
    GIT_CORE / "git-completion.zsh",
    Path("/usr/share/doc/git/contrib/completion/git-completion.zsh"),
)
PRINT_CD_FILE = 'printf "%s\\n" "${GIT_WT_CD_FILE-unset}"'
SHORT_NAMES = ("gw", "gwa", "gwsw", "gwh", "gwls", "gwrm", "gwst")


COMPINIT = "autoload -Uz compinit && compinit -D -u"


def eval_shell_init(shell: str) -> str:
    """Return the rc-file line that loads the integration."""
    return f'eval "$(git-wt shell-init {shell})"'


def run_shell(
    shell: str,
    body: str,
    *,
    cwd: Path,
    load: str | None = None,
    path_dirs: Sequence[Path] = (),
) -> subprocess.CompletedProcess[str]:
    """Run ``body`` in a fresh ``shell`` after ``load``, which defaults to the rc line.

    ``shell`` is a shell name or the path of one. ``path_dirs`` come first on PATH.
    """
    binary = shutil.which(shell)
    if binary is None or not GIT_WT.is_file():
        pytest.skip(f"needs {shell} and the git-wt console script")
    skip = {"BASH_ENV", "ENV", CD_FILE_ENV}
    env = {key: value for key, value in os.environ.items() if key not in skip}
    env["PATH"] = os.pathsep.join(
        [*map(str, path_dirs), str(BIN_DIR), env.get("PATH", "")],
    )
    name = Path(shell).name
    script = f"{eval_shell_init(name) if load is None else load}\n{body}"
    return subprocess.run(  # noqa: S603
        [binary, *SHELL_FLAGS[name], "-c", script],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def fake_program(directory: Path, name: str, body: str) -> Path:
    """Write a ``name`` script into ``directory`` that runs ``body``; return the dir."""
    directory.mkdir(exist_ok=True)
    write_script(directory / name, body)
    return directory


def source_saved_init(runner: CliRunner, shell: str, path: Path) -> str:
    """Save ``shell-init`` output for the test temp dir; return a line sourcing it."""
    path.write_text(runner.invoke(cli, ["shell-init", shell]).stdout)
    return f". {shlex.quote(str(path))}"


def scratch_dir(tmp_path: Path) -> Path:
    """Return a directory holding one directory and one file.

    Completing there shows whether the shell fell back to file names.
    """
    scratch = tmp_path / "scratch"
    (scratch / "only-dir").mkdir(parents=True)
    (scratch / "only-file").touch()
    return scratch


def bash_tab(
    bash: str,
    words: Sequence[str],
    *,
    cwd: Path,
    load: str,
    line: str | None = None,
) -> list[str]:
    """Return COMPREPLY after ``bash`` completes the last of ``words``.

    The completion function is the one ``complete -F`` registered for ``words[0]``.
    ``line`` is the command line bash split into ``words``; it defaults to the words
    joined with spaces.
    """
    line = " ".join(words) if line is None else line
    body = "\n".join(
        [
            f"COMP_WORDS=({shlex.join(words)})",
            f"COMP_CWORD={len(words) - 1}",
            f"COMP_LINE={shlex.quote(line)}",
            "COMP_POINT=${#COMP_LINE}",
            'spec=$(complete -p -- "${COMP_WORDS[0]}") || exit',
            "spec=${spec#* -F }",
            '"${spec%% *}"',
            'printf "%s\\n" "${#COMPREPLY[@]}"',
            'printf "[%s]\\n" "${COMPREPLY[@]}"',
        ],
    )
    result = run_shell(bash, body, cwd=cwd, load=load)
    assert result.returncode == 0, result.stderr
    count, *found = result.stdout.splitlines()
    return [item[1:-1] for item in found[: int(count)]]


ZPTY_DRIVER = """\
zmodload zsh/zpty zsh/zselect || exit 3
capture={capture}
: >| $capture
zpty z TERM=xterm zsh -f -i || exit 4
{sends}
deadline=$(( SECONDS + 30 ))
while (( $(wc -l < $capture) < {count} )) && (( SECONDS < deadline )); do
    zpty -r -t z junk 2>/dev/null || zselect -t 5
done
zpty -d z
cat -- $capture
"""


def zsh_quote(text: str) -> str:
    """Quote ``text`` as a zsh ``$'...'`` string."""
    return "$'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"


def zsh_tab(
    tmp_path: Path,
    setup: Sequence[str],
    steps: Sequence[str],
    path_dirs: Sequence[Path] = (),
) -> list[str]:
    """Type into an interactive zsh and return each completed line.

    The ``setup`` lines run first. A step ending in a newline runs as a command;
    any other step is typed, completed with one TAB, and captured. ``path_dirs``
    come first on PATH.
    """
    capture = tmp_path / "captured"
    widget = (
        f'function _capture {{ print -r -- "$BUFFER" >> {shlex.quote(str(capture))};'
        " BUFFER=; }; zle -N _capture; bindkey '^Xc' _capture"
    )
    lines = ["PS1='$ '", *setup, widget]
    sends = [f"zpty -w z {zsh_quote(line)}" for line in lines]
    count = 0
    for step in steps:
        if step.endswith("\n"):
            sends.append(f"zpty -w z {zsh_quote(step.rstrip())}")
        else:
            sends.append(f"zpty -w -n z {zsh_quote(step)[:-1]}\\t\\x18c'")
            count += 1
    driver = ZPTY_DRIVER.format(
        capture=shlex.quote(str(capture)),
        sends="\n".join(sends),
        count=count,
    )
    result = run_shell("zsh", driver, cwd=tmp_path, load="", path_dirs=path_dirs)
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


@pytest.mark.parametrize(
    ("shell", "registration"),
    [
        ("bash", "complete -F _git_wt_completion git-wt"),
        ("zsh", "compdef _git_wt_completion git-wt"),
    ],
)
def test_shell_init_prints_functions_and_completion(
    runner: CliRunner,
    shell: str,
    registration: str,
) -> None:
    """The output defines both functions and guarded completion, with no stderr."""
    result = runner.invoke(cli, ["shell-init", shell])
    assert result.exit_code == ExitCode.OK, result.output
    assert "function git-wt {" in result.stdout
    assert "function git {" in result.stdout
    assert f"temp_dir={shlex.quote(str(TEMP_DIR.path))} " in result.stdout
    assert TEMP_DIR_MARK not in result.stdout
    assert f"{COMPLETE_VAR}={shell}_complete" in result.stdout
    assert registration in result.stdout
    assert result.stderr == ""


def test_shell_init_rejects_other_shells(runner: CliRunner) -> None:
    """Only zsh and bash are supported."""
    assert runner.invoke(cli, ["shell-init", "fish"]).exit_code == ExitCode.USAGE


def test_binary_answers_the_scripts_variable() -> None:
    """The binary answers completion requests on the variable the scripts set."""
    if not GIT_WT.is_file():
        pytest.skip("needs the git-wt console script")
    env = {
        **os.environ,
        COMPLETE_VAR: "bash_complete",
        "COMP_WORDS": "git-wt shell-init ",
        "COMP_CWORD": "2",
    }
    result = subprocess.run(  # noqa: S603
        [str(GIT_WT)],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stdout.split() == ["plain,bash", "plain,zsh"]


@BOTH_SHELLS
def test_init_loads_silently(shell: str, tmp_path: Path) -> None:
    """Loading the integration prints nothing, with or without completion support."""
    result = run_shell(shell, "", cwd=tmp_path)
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


@BOTH_SHELLS
def test_function_makes_a_private_cd_file_and_removes_it(
    shell: str,
    tmp_path: Path,
    temp_dir: Path,
    runner: CliRunner,
) -> None:
    """The cd file is made in the temp dir, created owner-only, and gone afterwards."""
    load = source_saved_init(runner, shell, tmp_path / "init.sh")
    fake = fake_program(tmp_path / "fake-bin", "git-wt", PRINT_CD_FILE)
    result = run_shell(shell, "git-wt add x", cwd=tmp_path, load=load, path_dirs=[fake])
    cd_file = Path(result.stdout.strip())
    assert cd_file.parent == temp_dir
    assert cd_file.name.startswith("cd-")
    assert not cd_file.exists()
    assert mode(temp_dir) == DIR_MODE


@BOTH_SHELLS
def test_function_skips_a_temp_dir_that_is_a_symlink(
    shell: str,
    tmp_path: Path,
    temp_dir: Path,
    runner: CliRunner,
) -> None:
    """A symlink where the temp dir belongs gets no cd file; git-wt runs without one."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    temp_dir.symlink_to(elsewhere)
    load = source_saved_init(runner, shell, tmp_path / "init.sh")
    fake = fake_program(tmp_path / "fake-bin", "git-wt", PRINT_CD_FILE)
    result = run_shell(shell, "git-wt add x", cwd=tmp_path, load=load, path_dirs=[fake])
    assert result.stdout.strip() == "unset"
    assert list(elsewhere.iterdir()) == []


@BOTH_SHELLS
def test_add_moves_the_shell(shell: str, project: Project) -> None:
    """Both spellings of add leave the shell in the new worktree."""
    body = "git wt add feat >&2\npwd\ngit-wt add feat2 >&2\npwd"
    result = run_shell(shell, body, cwd=project.main)
    assert result.returncode == 0, result.stderr
    first, second = result.stdout.splitlines()
    assert same_path(first, project.worktree_path("u/test/feat"))
    assert same_path(second, project.worktree_path("u/test/feat2"))


@BOTH_SHELLS
def test_switch_moves_the_shell(shell: str, project: Project) -> None:
    """Both spellings of switch leave the shell in the named worktree."""
    make_worktree(project, "u/test/feat")
    make_worktree(project, "release/2.4.0")
    body = "git wt switch feat >&2\npwd\ngit-wt switch release/2.4.0 >&2\npwd"
    result = run_shell(shell, body, cwd=project.main)
    assert result.returncode == 0, result.stderr
    first, second = result.stdout.splitlines()
    assert same_path(first, project.worktree_path("u/test/feat"))
    assert same_path(second, project.worktree_path("release/2.4.0"))


@BOTH_SHELLS
def test_remove_from_inside_moves_to_main(shell: str, project: Project) -> None:
    """Removing the worktree the shell is in leaves the shell in main/."""
    path = make_worktree(project, "u/test/feat")
    result = run_shell(shell, "git wt remove feat >&2\npwd", cwd=path)
    assert result.returncode == 0, result.stderr
    assert same_path(result.stdout.strip(), project.main)
    assert "still inside" not in result.stderr
    assert not path.exists()


@BOTH_SHELLS
def test_failure_keeps_status_and_directory(shell: str, project: Project) -> None:
    """A failing command returns its exit status and leaves the shell where it was."""
    body = 'git wt remove nope >&2\necho "rc=$?"\npwd'
    result = run_shell(shell, body, cwd=project.main)
    status, directory = result.stdout.splitlines()
    assert status == f"rc={ExitCode.FAILURE:d}"
    assert same_path(directory, project.main)


@BOTH_SHELLS
def test_other_git_commands_pass_through(shell: str, project: Project) -> None:
    """Every other git command reaches git; git wt --help shows git-wt's own help."""
    body = "git rev-parse --show-toplevel\ngit wt --help"
    result = run_shell(shell, body, cwd=project.main)
    assert result.returncode == 0, result.stderr
    assert same_path(result.stdout.splitlines()[0], project.main)
    assert "Usage: git-wt" in result.stdout


@BOTH_SHELLS
def test_failed_mktemp_falls_back_to_the_hint(
    shell: str,
    project: Project,
    tmp_path: Path,
) -> None:
    """Without a cd file the command still runs and prints only the cd to run."""
    fake = fake_program(tmp_path / "fake-bin", "mktemp", "exit 1")
    body = f'export SHELL=/bin/{shell}\ngit wt add feat\necho "rc=$?"\npwd'
    result = run_shell(shell, body, cwd=project.main, path_dirs=[fake])
    *_, status, directory = result.stdout.splitlines()
    assert "  cd " in result.stdout
    assert "shell-init" not in result.stderr
    assert status == "rc=0"
    assert same_path(directory, project.main)


@pytest.mark.parametrize("compinit_first", [True, False])
def test_zsh_registers_completion(tmp_path: Path, *, compinit_first: bool) -> None:
    """git-wt gets completion whether the rc line comes before or after compinit.

    Before compinit, registration waits for the first prompt (a precmd hook).
    """
    rc_line = eval_shell_init("zsh")
    if compinit_first:
        load = f"{COMPINIT}\n{rc_line}"
    else:
        load = (
            f"{rc_line}\n{rc_line}\n{COMPINIT}\nfor f in $precmd_functions; do $f; done"
        )
    body = 'print -r -- "${_comps[git-wt]} ${+functions[__git_wt_compdef]}"'
    result = run_shell("zsh", body, cwd=tmp_path, load=load)
    assert result.stdout.split() == ["_git_wt_completion", "0"]
    assert result.stderr == ""


def test_zsh_adds_wt_to_git_user_commands(tmp_path: Path) -> None:
    """`git w<TAB>` lists wt; the user's own entries stay and wt is added once."""
    style = "':completion:*:*:git:*' user-commands"
    rc_line = eval_shell_init("zsh")
    load = f"zstyle {style} foo:bar\n{rc_line}\n{rc_line}"
    body = f"zstyle -a {style} found\nprint -rl -- $found"
    result = run_shell("zsh", body, cwd=tmp_path, load=load)
    assert result.stdout.splitlines() == [
        "foo:bar",
        "wt:manage git worktrees in a fixed project layout",
    ]


@EVERY_BASH
def test_bash_registers_completion(bash: str, tmp_path: Path) -> None:
    """Every bash version, 3.2 included, registers completion for git-wt."""
    result = run_shell(bash, "complete -p git-wt", cwd=tmp_path)
    assert result.stdout.strip() == "complete -F _git_wt_completion git-wt"
    assert result.stderr == ""


@BOTH_SHELLS
def test_git_dash_c_prints_the_cd_but_no_rc_line(
    shell: str,
    project: Project,
    tmp_path: Path,
) -> None:
    """`git -C DIR wt` runs the binary directly; the loaded integration still counts."""
    body = f"export SHELL=/bin/{shell}\ngit -C {shlex.quote(str(project.main))} wt home"
    result = run_shell(shell, body, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    assert "cd " in result.stdout
    assert "shell-init" not in result.stderr


@BOTH_SHELLS
def test_subshell_prints_the_hint(shell: str, project: Project) -> None:
    """Inside $(...) the shell cannot move, so git-wt prints only the cd to run."""
    body = "\n".join(
        [
            f"export SHELL=/bin/{shell}",
            "out=$(git wt add feat 2>&1)",
            'printf "%s\\n" "$out"',
            "pwd",
        ],
    )
    result = run_shell(shell, body, cwd=project.main)
    assert result.returncode == 0, result.stderr
    assert "  cd " in result.stdout
    assert "shell-init" not in result.stdout
    assert same_path(result.stdout.splitlines()[-1], project.main)


@EVERY_BASH
def test_bash_completes_git_wt(bash: str, project: Project, tmp_path: Path) -> None:
    """git-wt completes worktree names and clone directories, and nothing for add."""
    make_worktree(project, "u/test/feat")
    scratch = scratch_dir(tmp_path)
    load = eval_shell_init("bash")
    remove = bash_tab(bash, ["git-wt", "remove", ""], cwd=project.main, load=load)
    clone = bash_tab(bash, ["git-wt", "clone", "url", ""], cwd=scratch, load=load)
    add = bash_tab(bash, ["git-wt", "add", ""], cwd=scratch, load=load)
    assert (remove, clone, add) == (["feat"], ["only-dir"], [])


@EVERY_BASH
def test_bash_joins_words_split_at_word_breaks(
    bash: str,
    project: Project,
    tmp_path: Path,
) -> None:
    """Words bash 4+ splits at : and @, as in a clone URL, are joined back."""
    make_worktree(project, "u/test/a@b")
    scratch = scratch_dir(tmp_path)
    load = eval_shell_init("bash")
    url = "git@github.com:o/r.git"
    words = ["git-wt", "clone", "git", "@", "github.com", ":", "o/r.git", ""]
    clone = bash_tab(bash, words, cwd=scratch, load=load, line=f"git-wt clone {url} ")
    words = ["git-wt", "switch", "u/test/a", "@"]
    line = "git-wt switch u/test/a@"
    switch = bash_tab(bash, words, cwd=project.main, load=load, line=line)
    assert (clone, switch) == (["only-dir"], ["@b"])


@EVERY_BASH
def test_bash_completes_git_wt_through_git(
    bash: str,
    project: Project,
    tmp_path: Path,
) -> None:
    """Git's bash completion hands `git wt` to git-wt, which adds the space itself."""
    if GIT_COMPLETION_BASH is None:
        pytest.skip("needs git's bash completion script")
    make_worktree(project, "u/test/feat")
    scratch = scratch_dir(tmp_path)
    load = f"{eval_shell_init('bash')}\n. {shlex.quote(str(GIT_COMPLETION_BASH))}"
    words = ["git", "wt", "remove", ""]
    in_main = bash_tab(bash, words, cwd=project.main, load=load)
    words = ["git", "-C", str(project.main), "wt", "remove", ""]
    elsewhere = bash_tab(bash, words, cwd=scratch, load=load)
    add = bash_tab(bash, ["git", "wt", "add", ""], cwd=scratch, load=load)
    assert (in_main, elsewhere, add) == (["feat "], ["feat "], [])


def test_zsh_tab_with_zsh_git_completion(project: Project, tmp_path: Path) -> None:
    """With zsh's own git completion, TAB completes both spellings.

    The rc line runs before compinit, as in an rc file that loads compinit late.
    """
    make_worktree(project, "u/test/feat")
    scratch = scratch_dir(tmp_path)
    link = tmp_path / "my proj"
    link.symlink_to(project.root)
    typed_main = f"{link}/main".replace(" ", "\\ ")
    lines = zsh_tab(
        tmp_path,
        setup=[
            f"cd {shlex.quote(str(scratch))}",
            eval_shell_init("zsh"),
            COMPINIT,
        ],
        steps=[
            f"git -C {typed_main} wt remove ",
            "git wt add ",
            "git wt sw",
            "git-wt clone x ",
            f"cd {shlex.quote(str(project.main))}\n",
            "git-wt remove ",
        ],
    )
    assert lines == [
        f"git -C {typed_main} wt remove feat ",
        "git wt add ",
        "git wt switch ",
        "git-wt clone x only-dir/",
        "git-wt remove feat ",
    ]


def test_zsh_tab_with_git_completion_zsh(project: Project, tmp_path: Path) -> None:
    """With git's git-completion.zsh as _git, `git wt` completes and offers no files."""
    if GIT_COMPLETION_ZSH is None or GIT_COMPLETION_BASH is None:
        pytest.skip("needs git's zsh and bash completion scripts")
    make_worktree(project, "u/test/feat")
    scratch = scratch_dir(tmp_path)
    style = "':completion:*:*:git:*' script"
    lines = zsh_tab(
        tmp_path,
        setup=[
            f"cd {shlex.quote(str(scratch))}",
            COMPINIT,
            f"zstyle {style} {shlex.quote(str(GIT_COMPLETION_BASH))}",
            f'functions[_git]="$(<{shlex.quote(str(GIT_COMPLETION_ZSH))})"',
            "compdef _git git",
            eval_shell_init("zsh"),
        ],
        steps=[
            "git wt add ",
            "git wt sw",
            f"cd {shlex.quote(str(project.main))}\n",
            "git wt remove ",
        ],
    )
    assert lines == ["git wt add ", "git wt switch ", "git wt remove feat "]


def counting_git_wt(tmp_path: Path) -> tuple[Path, Path]:
    """Return a bin dir whose git-wt logs each completion request, and the log."""
    calls = tmp_path / "calls"
    body = (
        f'[ -n "${{{COMPLETE_VAR}:-}}" ] && echo x >> {shlex.quote(str(calls))}\n'
        f'exec {shlex.quote(str(GIT_WT))} "$@"'
    )
    return fake_program(tmp_path / "fake-bin", "git-wt", body), calls


def test_zsh_asks_git_wt_once_per_tab(project: Project, tmp_path: Path) -> None:
    """With a matcher-list, zsh retries each completer; git-wt still runs once a TAB."""
    make_worktree(project, "u/test/feat")
    fake, calls = counting_git_wt(tmp_path)
    lines = zsh_tab(
        tmp_path,
        setup=[
            f"cd {shlex.quote(str(project.main))}",
            COMPINIT,
            "zstyle ':completion:*' matcher-list '' 'm:{a-z}={A-Z}' 'r:|=*'",
            eval_shell_init("zsh"),
        ],
        steps=["git-wt switch zzz", "git wt switch zzz", "git-wt switch fe"],
        path_dirs=[fake],
    )
    assert lines == ["git-wt switch zzz", "git wt switch zzz", "git-wt switch feat "]
    assert len(calls.read_text().splitlines()) == len(lines)


def test_zsh_menu_tab_reuses_the_answer(project: Project, tmp_path: Path) -> None:
    """The TAB that starts menu completion on a listed line asks git-wt nothing."""
    make_worktree(project, "u/test/alpha")
    make_worktree(project, "u/test/beta")
    fake, calls = counting_git_wt(tmp_path)
    lines = zsh_tab(
        tmp_path,
        setup=[
            f"cd {shlex.quote(str(project.main))}",
            COMPINIT,
            eval_shell_init("zsh"),
        ],
        steps=["git-wt switch \t"],
        path_dirs=[fake],
    )
    assert lines[0].startswith("git-wt switch alpha")
    assert len(calls.read_text().splitlines()) == 1


def print_functions(names: Sequence[str]) -> str:
    """Return a shell line that prints each of ``names`` that is a function."""
    return (
        f"for name in {' '.join(names)}; do"
        ' typeset -f "$name" >/dev/null 2>&1 && echo "$name"; done'
    )


def run_with_aliases(
    shell: str,
    body: str,
    *,
    cwd: Path,
    before: str = "",
    path_dirs: Sequence[Path] = (),
) -> subprocess.CompletedProcess[str]:
    """Run ``body`` after ``before`` and the rc line, expanding the aliases they set.

    zsh parses a whole ``-c`` script before running it, so ``body`` goes through eval;
    bash expands aliases outside interactive shells only with ``expand_aliases``.
    """
    expand = "shopt -s expand_aliases" if shell == "bash" else ""
    load = f"{expand}\n{before}\n{eval_shell_init(shell)}"
    script = f"eval {shlex.quote(body)}"
    return run_shell(shell, script, cwd=cwd, load=load, path_dirs=path_dirs)


@BOTH_SHELLS
def test_short_names_move_the_shell(shell: str, project: Project) -> None:
    """The short names run git-wt through its function, so the shell moves."""
    body = "gwa feat >&2\npwd\ngw home >&2\npwd"
    result = run_with_aliases(shell, body, cwd=project.main)
    assert result.returncode == 0, result.stderr
    added, home = result.stdout.splitlines()
    assert same_path(added, project.worktree_path("u/test/feat"))
    assert same_path(home, project.main)


@BOTH_SHELLS
def test_free_gw_defines_every_short_name(shell: str, tmp_path: Path) -> None:
    """With gw free, every short name is defined, and loading again keeps them."""
    before = eval_shell_init(shell)
    result = run_with_aliases(
        shell,
        print_functions(SHORT_NAMES),
        cwd=tmp_path,
        before=before,
    )
    assert result.stdout.split() == list(SHORT_NAMES)


@BOTH_SHELLS
def test_rc_file_can_redefine_gw_later(shell: str, tmp_path: Path) -> None:
    """A gw function defined after the rc line replaces gw and leaves git-wt alone."""
    body = "gw() { echo mine; }\ngw\ngit wt --version"
    result = run_with_aliases(shell, body, cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    mine, version = result.stdout.splitlines()
    assert mine == "mine"
    assert version.startswith("git-wt, version")


@BOTH_SHELLS
@pytest.mark.parametrize("owner", ["alias", "function", "command"])
def test_taken_gw_defines_no_short_names(
    shell: str,
    owner: str,
    tmp_path: Path,
) -> None:
    """Whatever already has the name gw keeps it, and no gw* name is defined."""
    before = ""
    path_dirs: list[Path] = []
    if owner == "alias":
        before = "alias gw='echo mine'"
    elif owner == "function":
        before = "function gw { echo mine; }"
    else:
        path_dirs.append(fake_program(tmp_path / "fake-bin", "gw", "echo mine"))
    body = f"gw\n{print_functions(SHORT_NAMES[1:])}"
    result = run_with_aliases(
        shell,
        body,
        cwd=tmp_path,
        before=before,
        path_dirs=path_dirs,
    )
    assert result.stdout.split() == ["mine"]
    assert result.stderr == ""


@EVERY_BASH
def test_bash_completes_short_names(bash: str, project: Project) -> None:
    """Bash completes gw and the gw* names as the git-wt commands they run."""
    make_worktree(project, "u/test/feat")
    load = eval_shell_init("bash")
    combo = bash_tab(bash, ["gwrm", ""], cwd=project.main, load=load)
    top = bash_tab(bash, ["gw", "remove", ""], cwd=project.main, load=load)
    command = bash_tab(bash, ["gw", "sw"], cwd=project.main, load=load)
    assert (combo, top, command) == (["feat"], ["feat"], ["switch"])


@EVERY_BASH
def test_bash_skips_a_short_name_redefined_later(bash: str, tmp_path: Path) -> None:
    """A gw* name the rc file redefines after the integration gets no git-wt answer."""
    load = f"{eval_shell_init('bash')}\nalias gwrm='echo mine'"
    assert bash_tab(bash, ["gwrm", ""], cwd=tmp_path, load=load) == []


def test_zsh_tab_completes_short_names(project: Project, tmp_path: Path) -> None:
    """Zsh completes gw and the gw* names as the git-wt commands they run."""
    make_worktree(project, "u/test/feat")
    lines = zsh_tab(
        tmp_path,
        setup=[
            f"cd {shlex.quote(str(project.main))}",
            eval_shell_init("zsh"),
            COMPINIT,
        ],
        steps=["gwrm ", "gw sw", "gwsw f"],
    )
    assert lines == ["gwrm feat ", "gw switch ", "gwsw feat "]


def test_zsh_skips_a_short_name_redefined_later(tmp_path: Path) -> None:
    """Under complete_aliases, a gw* name the rc file aliases later completes files."""
    scratch = scratch_dir(tmp_path)
    lines = zsh_tab(
        tmp_path,
        setup=[
            "setopt complete_aliases",
            f"cd {shlex.quote(str(scratch))}",
            eval_shell_init("zsh"),
            "alias gwrm='echo mine'",
            COMPINIT,
        ],
        steps=["gwrm only-f"],
    )
    assert lines == ["gwrm only-file "]
