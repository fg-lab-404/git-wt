#!/usr/bin/env bash
# Give this Git worktree its own hooks directory, so its hook runs this worktree's .venv prek.
set -euo pipefail

# Absolute path of the git dir shared by all worktrees (holds the repo-wide config).
common_dir="$(git rev-parse --path-format=absolute --git-common-dir)"

# Worktree-local config needs extensions.worktreeConfig; enable it only once.
if [[ "$(git config --type=bool --get extensions.worktreeConfig)" != true ]]; then
    # Once the extension is on, these two keys must live in the main worktree's config.worktree.
    for key in core.bare core.worktree; do
        # The key's value in the shared config, empty when unset.
        value="$(git config --file "$common_dir/config" --get "$key" || true)"
        # Unset keys and core.bare=false can stay where they are.
        if [[ -z "$value" || "$value" == false ]]; then
            continue
        fi
        # Copy the key into the main worktree's config.worktree.
        git config --file "$common_dir/config.worktree" "$key" "$value"
        # Remove it from the shared config.
        git config --file "$common_dir/config" --unset "$key"
    done
    # Turn on worktree-local config for the whole repo.
    git config extensions.worktreeConfig true
fi

# Point this worktree's hooks at its own git dir, where `prek install` will write them.
git config --worktree core.hooksPath "$(git rev-parse --absolute-git-dir)/hooks"
