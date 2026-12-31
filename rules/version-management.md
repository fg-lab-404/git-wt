# Versioning and releases

The version comes from Git tags through hatch-vcs, and `pyproject.toml` has no version field. Commitizen cuts releases from the Conventional Commits since the last tag, and towncrier builds `CHANGELOG.md` from the news fragments in `changes/`. Release tags and the release sections of `CHANGELOG.md` come only from `cz bump`.

## When to run what

- After cloning, or after the dependencies in `pyproject.toml` change: `make env`.
- Every commit message is a Conventional Commit, and its type picks the next version: `feat` → minor; `fix`, `refactor`, `perf` → patch; `!` after the type or a `BREAKING CHANGE:` footer → major (minor while `major_version_zero` is set in `[tool.commitizen]`); other types → no release.
- Keep the changelog short. Most commits get no news fragment, and a release needs one fragment with one line that sums it up. `make news TYPE=<type> ID=<issue or PR number> MSG="<one line>"` writes a fragment, and `ID=+` writes one with no number. `<type>` is `feature`, `bugfix`, `doc`, `removal` or `misc`, and a `misc` entry shows only its number. Without `ID`, `make news` uses the number GitHub assigns next, taken from the parent repository in a fork.
- The user asks what the next release would be: `uv run cz bump --dry-run --yes` shows the version, and `v=$(uv run cz bump --get-next --yes) && uv run towncrier build --draft --version "$v"` shows its changelog section.

## Releasing

Release only when the user asks for one, in words like "release", "publish the tag", "cut a version" or "bump the version". That request covers every step below, the push included.

1. Run `git fetch` and `git status -sb`. The branch must be the one the project releases from (usually `main`), not behind its remote, with a clean working tree. If any of this fails, tell the user what is off and stop. Note the current commit (`git rev-parse HEAD`).
2. Run `uv run cz bump --dry-run --yes`. `NO_COMMITS_FOUND` and `NO_COMMITS_TO_BUMP` mean there is nothing to release: tell the user and stop.
3. If `changes/` has no fragment, write one line that sums up the release with `make news TYPE=<type> ID=+ MSG="<one line>"`, and commit it with a `docs:` message, which leaves the version from step 2 unchanged.
4. Run `uv run --locked cz bump --yes`, which is `make bump` with the first-release question answered. It writes `CHANGELOG.md`, commits `bump: version X → Y`, and creates the tag `vY`, signed with the Git signing key.
5. Run `git push --atomic --follow-tags`.
6. Report the new version, the tag, and its `CHANGELOG.md` section.

If a step fails, report its output and stop. To undo a release that has not reached the remote, ask the user first, then delete the tag if it was created (`git tag -d vY`) and run `git reset --hard <commit from step 1>`. After a rejected push, run `git pull --rebase` next and start again from step 1.
