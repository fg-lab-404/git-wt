# Ideas

## Lock task folders across projects

`git wt add --task` and `git wt task remove` lock one project at a time, so commands run from different projects at the same moment can race on a task folder's marker (`.git-wt-task.toml`). For example, one `git wt add --task` creates a new task folder, its worktree fails, and its cleanup deletes the marker and the folder while another project's `git wt add --task` is joining the same folder. That project's worktree then ends up in a folder that is no longer a task. `git wt task remove` racing with `git wt add --task` has the same problem.

Idea: give each task folder its own lock, taken before any project lock and held while a command reads or changes the marker, the way `locking.project_lock` locks a project.

## Config from a pull request

`git wt add <pr>` copies the manifest files and runs the `post_create` hooks from the project's config: `main/tooling/git-wt.toml`, else `<project>/git-wt.toml`. A pull request that changes its own `tooling/git-wt.toml`, for example to add a setup step its code needs, still gets the local settings.

Idea: let a pull request's `tooling/git-wt.toml` override the local settings for that pull request's worktree, behind an opt-in flag on `git wt add` such as `--pr-config`. git-wt shows the pull request's `post_create` commands and asks before running them, since for a pull request from a fork they come from the fork's author.
