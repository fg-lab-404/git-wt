# AGENTS.md — git-wt

Project-specific instructions for coding agents working in this repository.

## Rules

Read the applicable rule file(s) before acting (paths are relative to the repository root, next to this `AGENTS.md`):

- [rules/llm-first-principles.md](rules/llm-first-principles.md) — read before planning, designing, or implementing changes (think before coding, simplicity first, surgical changes, goal-driven execution)
- [rules/version-management.md](rules/version-management.md) — read before versioning, writing changelog news fragments, or cutting a release
- [rules/function-naming-rules.md](rules/function-naming-rules.md) — read before defining or renaming functions, methods, nested helpers, or callbacks
- [rules/docstring-rules.md](rules/docstring-rules.md) — read before writing or editing docstrings or doc comments
- [rules/comment-rules.md](rules/comment-rules.md) — read before writing or editing code or comments (decision-block signposts, rationale comments), or before explaining code in this repository
- [rules/md-rules.md](rules/md-rules.md) — read before writing or editing Markdown (never hard-wrap; one line per paragraph)
- [rules/pre-commit-hook.md](rules/pre-commit-hook.md) — read before editing `.pre-commit-config.yaml`, fixing a failing hook, changing a lint or format rule, or running `uv add`, `uv remove`, `uv lock`, or `make env`

## AGENTS.md and CLAUDE.md

`AGENTS.md` is the single source of truth for coding-agent instructions and rule links in this repository. `CLAUDE.md` is a pure `@AGENTS.md` importer containing only `# CLAUDE.md` and `@AGENTS.md`.

- Place all project instructions, prompts, and rule links in `AGENTS.md`.
- When other instructions, prompts, or `@` imports appear in `CLAUDE.md` (including during Copier template applies, updates, or conflict resolution), move them into `AGENTS.md`, add a link under `## Rules` for each imported rule file with a brief read-before summary based on that file's contents, and leave `CLAUDE.md` containing only `# CLAUDE.md` and `@AGENTS.md`.

## Documentation: state the decision, not the alternatives

When writing or editing docs, READMEs, help text, or setup/output messages, describe how the system works **now**. Once a design decision is settled, the docs reflect it as the way things are — they don't retrace how we got there.

- **Don't mention what was rejected.** No "rather than X", "instead of X", "not X", "we don't do X".
- **Don't justify the choice by the problem it avoids.** No "otherwise…", "this prevents…", "X would cause…".
- State what happens, then stop.

Why an alternative was rejected — or what failure a choice prevents — belongs in the commit message, PR description, or a design doc, not in the docs that describe current behavior.

> Bad: "The config is generated at setup rather than shipped on disk, since a committed config makes the tool warn on every command."
>
> Good: "The config is generated at setup."

## git-wt project

### Commands

- `make test` runs every prek hook on all files, then pytest. For a fast loop, run `uv run pytest tests/<module>_test.py -k <name>`; add `-n0` to turn off xdist for `pdb` or ordered output.
- `make test PYTEST_PYTHON=3.13` runs pytest on Python 3.13 in `.venv313`, and `make test-all-python` runs it on every version in `PYTHON_VERSIONS`.
- `uv run git-wt …` runs this checkout's code. A bare `git-wt` may be the user's global uv tool install.
- `add` and `remove` act on the git-wt project around the working directory, and this checkout may sit inside one. Try them by hand in a throwaway project made with `uv run git-wt clone` into a temp dir.

### Code

- ruff runs with `select = ["ALL"]` and ty with `--error all`, so every function needs full type hints and a docstring.
- User-facing output goes through `git_wt.console`. Subprocesses go through `git_wt.proc`, git through `external_clis/git.py`, uv through `external_clis/uv.py`, and repository hosting providers (`gh` and `glab`) through `providers/`.
- Failures raise a `GitWtError` subclass from `errors.py`; its `exit_code` becomes the process exit status.
- Commands that change worktrees run inside `locking.locked_project()`.
- `git-wt hook worktree-create` prints only the new worktree's path on stdout, which Claude Code reads. Every other line goes to stderr.
- A subcommand is a module in `commands/` that exposes `cli` and is listed in `LAZY_SUBCOMMANDS` in `cli.py`. A group can be a package instead, as `commands/task/` and `commands/self_cmd/` are: its `__init__.py` exposes the group as `cli`, and each subcommand is a module that exposes its own `cli`.

### Tests

- Test files are named `<module>_test.py`.
- Tests use real git repos from the `project` and `origin` fixtures in `tests/conftest.py`, drive the CLI with click's `CliRunner`, and import shared helpers from `tests.conftest`.
- `gh` and `glab` always fail in tests. A test that needs one writes a scripted binary into the `bin_dir` fixture.

### Keep in sync

These facts live in more than one place; change all copies together:

- Layout tree: `README.md` and `HELP` in `cli.py`.
- Config keys and defaults: `config.py` and `src/git_wt/git-wt.toml`.
- Exit codes: `ExitCode` in `errors.py` and the table in `docs/troubleshooting.md`.
- Temp dir location: `_TEMP_DIR_PATH` in `tempdir.py`, the `TempDir` docstring, and the Logs entry in `docs/troubleshooting.md`.
- Short names: `__git_wt_short` in `shells/shell.sh`, `SHORT_NAMES` in `tests/shell_init_test.py`, and the table in the README Aliases section.
- Lowest supported Python: the floor of `requires-python` in `pyproject.toml` and the first of `PYTHON_VERSIONS` in `Makefile`.

### Copier

The Copier templates listed in `devtools/copier/answers.*.yml` provide base content. Edit any file they generate, this one included, to fit this project.
