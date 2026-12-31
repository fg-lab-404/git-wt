# Troubleshooting

- **Logs:** every run appends its progress, warnings, and errors to `/tmp/git-wt-<uid>/log-<YYYY-MM-DD>.txt`, where `<uid>` is your numeric user id (`id -u`), and log files older than 14 days are deleted. Set `GIT_WT_DEBUG=1` to also record each command git-wt runs and its exit code; tab completion is logged only then. The same directory holds the lock file of each project and task folder while a git-wt command runs in it, and the shell integration's cd files; only you can open it.
- **`origin/HEAD is not set`:** run `git remote set-head origin --auto` in `main/`.
- **`main/tooling/git-wt.toml is not committed`:** projects cloned with an older git-wt keep their config there, and `git clean` in `main/` deletes it. Run `git-wt self migrate` to move it to `<project-root>/git-wt.toml`, or commit it to share it with the team.
- **`<project-root>/git-wt.toml is ignored`:** the repo commits `tooling/git-wt.toml`, which takes precedence. Move the settings you need into `main/tooling/git-wt.toml`, then delete `<project-root>/git-wt.toml`.
- **`git-wt add` prints a `cd` line instead of moving the shell:** check that the [shell integration](../README.md#install) is loaded and that `type git-wt` reports a shell function.
- **`gw` is not found, or runs something else:** the shell integration sets `gw` and the other short names only when nothing is named `gw` above its `eval` line. `type gw` shows what has the name.
- **Tab completion offers nothing after `git-wt`:** check that the shell integration is loaded. Worktree names complete only inside a git-wt project.
- **`git-wt list` shows no pull/merge requests:** install [gh](https://cli.github.com) (`gh auth login`) for GitHub or [glab](https://gitlab.com/gitlab-org/cli) (`glab auth login`) for GitLab. For a self-hosted host whose domain does not contain `github` or `gitlab`, set `[provider] type = "github"` or `"gitlab"` in `git-wt.toml`.
- **`git-wt list` shows `unknown` in the pull/merge request column:** the provider CLI could not look the row up, and the warning under the list gives the reason. A PR/MR worktree also reads `unknown` when the CLI resolves its number in another repository than the recorded URL; run `gh repo set-default` (GitHub) or `glab config set remote_alias <remote>` (GitLab) in `main/`.
- **`git-wt add`, `git-wt task new` or `git-wt task add` says `pass --remote to check it out`:** the name is a pull/merge request reference, or a remote already has the branch; the error names it. Run the same command with `--remote` to check it out from the remote. If `git-wt task new` created the task folder because its other repos succeeded, run `git-wt task add --remote <repo>` inside it for each repo that failed.
- **`git-wt add --remote` says `no remote has branch`:** no remote has the template's branch or the name as given. Use the branch's name on the remote; the error lists remote branches whose names end alike. If no remote has it, add one with `git remote add`.
- **`git-wt add --remote <pull/merge request>` says `gh` or `glab` is not installed or not authenticated:** install [gh](https://cli.github.com) and run `gh auth login` (GitHub), or install [glab](https://gitlab.com/gitlab-org/cli) and run `glab auth login` (GitLab).
- **`git-wt add --remote <URL>` says the URL is not this project's repository:** run `gh repo set-default` (GitHub) or `glab config set remote_alias <remote>` (GitLab) in `main/` to pick the repository the CLI queries.
- **`git push` fails in a pull/merge request's worktree:** its local branch (`pr/…` or `mr/…`) has another name than the source branch. Run the `git push <remote> HEAD:<branch>` that git prints, or set `git config push.default upstream`.
- **`git-wt remove` or `git-wt pull` refuses a pull/merge request's worktree:** its branch has commits that neither the PR/MR nor a remote holds: your own, or ones the author has since rewritten. Pass `--force` to delete them.
- **`git pull` in a pull/merge request's worktree fails with `Need to specify how to reconcile divergent branches`:** the author rewrote the branch. Run `git-wt pull`, which resets the branch to the PR/MR's latest head.
- **`git-wt add --remote <pull/merge request>` fails on a branch or folder named `pr` or `mr`:** GitHub PR branches live under `pr/` and GitLab MR branches live under `mr/`, so a branch or folder with that name blocks them. Rename it.
- **Claude Code fails to enter the worktree:** the `WorktreeCreate` hook prints only the path on stdout; the log file shows the failing command.
- **A task folder was moved or renamed:** git loses track of its worktrees. Run `git-wt repair` inside the task folder.
- **A project folder was moved or renamed outside git-wt:** git-wt prompts you to run `git-wt repair` inside the project. `git-wt repair` re-links worktrees, renames matching task folder checkouts when free, updates task configs, and updates moved pull/merge request URLs. After renaming a remote repository, also run `git remote set-url origin <new-url>` in `main/`. Use `git-wt rename <target>` to rename or move a project folder in one step.

## Exit codes

| Code | Meaning         |
| ---- | --------------- |
| 0    | Success         |
| 1    | General failure |
| 2    | Usage error     |
| 3    | Config error    |
| 4    | Git error       |
| 5    | Lock timeout    |

The `hook` subcommands exit 0 or 1 only.
