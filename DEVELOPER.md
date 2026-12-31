# Developing git-wt

git-wt is installed from a local checkout with [uv](https://docs.astral.sh/uv/).

## Install

```bash
git clone git@github.com:fg-lab-404/git-wt.git
cd git-wt
uv tool install .
```

uv installs a snapshot of this checkout. `uv run git-wt …` runs the checkout's code, for trying changes before installing them.

uv puts the `git-wt` command in `~/.local/bin`. If that directory is not on your `PATH`, run `uv tool update-shell` and open a new shell.

Check the install, then load the [shell integration](README.md#install):

```bash
git-wt --version
```

## Update

`git-wt self update` pulls the checkout the install was built from and reinstalls from it with the install's own options, so an editable install stays editable. It refreshes the version `git-wt --version` reports and installs new dependencies. Open a new shell afterward to load shell integration changes.

```bash
git-wt self update
```

## Uninstall

```bash
uv tool uninstall git-wt
```
