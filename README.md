# git-wt

A git worktree manager with a fixed project layout, shareable config for local files and setup hooks, GitHub PR and GitLab MR support, multi-repo tasks, and code agent integration.

## Layout

`git-wt clone` creates a project root with these entries:

```text
<project-root>/
├── git-wt.toml                          # project config (written by `clone`)
├── main/                                # full clone, canonical checkout
│   ├── .claude/settings.local.json      # Claude Code hooks (written by `code-agent enable claude-code`)
│   └── tooling/git-wt.toml              # committed project config; takes precedence when present
└── worktrees/
    ├── u/your-name/auth-refactor/
    ├── release/2.4.0/
    ├── pr/your-name/pr-1234-add-a-cool-feature/   # GitHub PRs
    └── mr/your-name/mr-1234-add-a-cool-feature/   # GitLab MRs
```

Each worktree's directory under `worktrees/` mirrors its branch name. `git-wt` commands run from anywhere inside the project root, including its subdirectories; `git-wt task add`, `task list`, and `task remove` run inside a task folder.

## Install

1. Install git-wt from a local checkout (if you have not installed `uv` yet, follow the [uv install instructions](https://docs.astral.sh/uv/getting-started/installation/)):

   ```bash
   git clone git@github.com:fg-lab-404/git-wt.git
   cd git-wt
   uv tool install .
   ```

2. Enable the shell integration. Add the line for your shell to its rc file.

   **zsh** (`~/.zshrc`)

   ```bash
   eval "$(git-wt shell-init zsh)"
   ```

   **bash** (`~/.bashrc`)

   ```bash
   eval "$(git-wt shell-init bash)"
   ```

3. Update git-wt. `git-wt self update` pulls the checkout git-wt was installed from and reinstalls git-wt from it. Open a new shell afterward to load shell integration changes.

   ```bash
   git-wt self update
   ```

## Repo service setup

`git-wt` uses `gh` (GitHub) or `glab` (GitLab) for pull/merge request features such as `git-wt list`, `git-wt add --remote`, and `git-wt remove --merged`.

1. If you have not installed Homebrew yet, follow the [Homebrew install instructions](https://brew.sh).

2. Install the CLI for your repo service, sign in, and verify your login:

   **GitHub** ([gh](https://cli.github.com))

   ```bash
   brew install gh
   gh auth login
   gh auth status
   ```

   **GitLab** ([glab](https://gitlab.com/gitlab-org/cli))

   ```bash
   brew install glab
   glab auth login
   glab auth status
   ```

### HTTPS vs SSH

During `auth login`, you will be asked to pick a Git protocol for cloning and pushing repositories:

| Protocol  | Remote URL example               | How it authenticates                                                                                             | Tradeoffs                                                                                                                                          |
| --------- | -------------------------------- | ---------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| **HTTPS** | `https://github.com/org/app.git` | Uses the token managed by `gh` or `glab` (stored in your OS keychain and configured as Git's credential helper). | No SSH keys to set up and works behind restrictive firewalls (port 443); tokens may need occasional re-login.                                      |
| **SSH**   | `git@github.com:org/app.git`     | Uses a local SSH key pair (`~/.ssh/`) whose public key is added to your GitHub or GitLab account.                | Keys do not expire on token rotation and handle multiple accounts cleanly via `~/.ssh/config`; requires one-time SSH key setup and port 22 access. |

**Recommendation:** choose **HTTPS** if you want the simplest setup — `gh auth login` and `glab auth login` configure Git credentials automatically with no SSH keys to manage, and it works on every network. Choose **SSH** if you already use SSH keys with GitHub or GitLab, or if you manage multiple accounts on the same host.

## Quick start

### Basic

```bash
# set up
git-wt clone git@github.com:org/app.git ~/code/app
cd ~/code/app/main
git-wt code-agent enable claude-code   # Claude Code creates its worktrees through git-wt

# see what exists
git-wt list                            # name, branch, local changes (+ staged, ~ modified, ? untracked), PR/MR or pushed/local (needs `gh` or `glab`)
# Example output:
#   auth-refactor    u/your-name/auth-refactor    +2 ~3 ?1    #42 open ✓ approved
#   release/2.4.0    release/2.4.0                clean       pushed
#   spike            u/your-name/spike            ~1          local

# create your own worktree
git-wt add auth-refactor               # worktrees/u/<you>/auth-refactor on branch u/<you>/auth-refactor

# check out someone else's work from a remote
git-wt add --remote 1234               # PR #1234 (pr/<author>/pr-1234-<head>) or GitLab MR !1234 (mr/<author>/mr-1234-<head>), forks included
git-wt add --remote your-name:add-a-cool-feature           # by GitHub fork head label (or group/project:branch on GitLab)
git-wt add --remote https://github.com/org/app/pull/1234   # by PR or MR URL
git-wt add --remote https://gitlab.com/org/team/app/-/merge_requests/1234
git-wt add --remote release/2.4.0      # a branch by its name on a remote, tracking it
git-wt add --remote auth-refactor      # your u/<you>/auth-refactor, pushed from another machine

# keep it current
git-wt pull pr-1234                    # bring a PR worktree to its latest version (`git-wt pull mr-1234` on GitLab)
git-wt pull                            # update the worktree you are in
git-wt pull --force                    # update even with local changes or unpushed commits

# move around
git-wt switch auth-refactor            # into a worktree from anywhere in the project
git-wt home                            # back to main/ from anywhere in the project
git-wt switch your-name/add-a-cool-feature   # by head branch, same-repo pull/merge requests

# rename or move the project folder
git-wt rename new-app                  # rename in place, updating worktrees, tasks, and PR/MR URLs

# clean up
git-wt remove auth-refactor            # inside a worktree, plain `git-wt remove` removes it
git-wt remove --merged                # remove every worktree whose PR/MR merged or landed (needs `gh` or `glab`)

# help
git-wt -h                              # list all commands; `git-wt <command> --help` for one
```

### Multi-repo tasks

When one task needs changes in several repos at once, put a worktree of each repo in one task folder and start your code agent there.

```bash
# set up: a task folder with a worktree of each project; the shell moves in
git-wt task new ~/tasks/fix-login ~/code/api ~/code/web
# Creates:
#   ~/tasks/fix-login/          # start the code agent here
#   ├── .git-wt-task.toml       # task config
#   ├── api/                    # worktree of ~/code/api, on branch u/<you>/fix-login
#   └── web/                    # worktree of ~/code/web, on branch u/<you>/fix-login
git-wt task new --remote ~/tasks/fix-login ~/code/api   # take the task's branch from a remote, as `git-wt add --remote` does

# inside the task folder
git-wt task add ~/code/shared-lib      # add another project's worktree
git-wt task list                       # each worktree's branch, local changes, and project
git-wt task remove                     # every worktree and its branch (when git-wt made it), then the folder

# inside a project
git-wt add fix-login --task ~/tasks/fix-login   # add this project's worktree; makes the folder a task on first use
git-wt switch fix-login                # into the task folder
git-wt list                            # task worktrees show last, under Tasks
```

## Aliases

When `gw` is not taken, the shell integration also sets these short names:

| Name   | Runs            |
| ------ | --------------- |
| `gw`   | `git-wt`        |
| `gwa`  | `git-wt add`    |
| `gwsw` | `git-wt switch` |
| `gwh`  | `git-wt home`   |
| `gwls` | `git-wt list`   |
| `gwrm` | `git-wt remove` |
| `gwst` | `git-wt status` |

## Submodules

A new worktree checks out the submodules committed for its branch. `git-wt pull` syncs submodules to the latest commit, and both `git-wt pull` and `git-wt remove` abort if a submodule has local changes or unpushed commits unless `--force` is passed.

## Configuration

Edit `<project-root>/git-wt.toml`. This example copies `.env` from `main/` into each new worktree and runs `uv sync` after the worktree is created, which sets up its venv:

```toml
version = 1

[manifest]
copy = [".env"]

[hooks]
post_create = ["uv sync"]
```

### Repository provider

`git-wt` supports GitHub (via `gh`) and GitLab (via `glab`), auto-detecting the provider from the project's git remotes. For self-hosted instances whose hostname does not name the provider, or to disable remote lookups, set `[provider]` in `git-wt.toml` (or commit it to `tooling/git-wt.toml` for the team):

```toml
[provider]
type = "gitlab"   # "auto" (default), "github", "gitlab", or "none"
```

### Naming

`git-wt add <topic>` names the branch and the worktree `u/<first-name>/<topic>` by default, where `<first-name>` is the first word of git's `user.name`. A topic with a slash is used as is.

```text
git-wt add auth-refactor   ->  u/<first-name>/auth-refactor
git-wt add feat/login      ->  feat/login
```

## Code agent support

### Claude Code

Run `git-wt code-agent enable claude-code` once. After that, Claude Code uses git-wt to create and organize its worktrees. `claude --worktree <name>` always creates a new worktree and fails when `<name>` already has one. `claude --worktree pr-1234` checks out pull request #1234, and `claude --worktree mr-1234` checks out merge request !1234.

## Troubleshooting

See [docs/troubleshooting.md](docs/troubleshooting.md) for logs, common problems, and exit codes.

## License

git-wt is available under the [MIT + No Capture License (MITNC-1.1)](LICENSE).
