# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

# shellcheck shell=bash
# Shell functions for zsh and bash, printed by `git-wt shell-init <shell>`.
# git-wt writes a directory to $GIT_WT_CD_FILE when the shell should cd there.

# Tells git-wt the integration is loaded, even when a command bypasses the functions.
export GIT_WT_SHELL_INIT=1

function git-wt {
    local temp_dir=@GIT_WT_TEMP_DIR@ cd_file dir rc=0
    # In a subshell (a pipeline, $(...)), git-wt runs without a cd file and
    # prints the cd to run.
    if [ "${BASH_SUBSHELL:-0}${ZSH_SUBSHELL:-0}" != 00 ]; then
        command git-wt "$@"
        return
    fi
    # The cd file goes in git-wt's temp directory, used only when it is a real
    # directory owned by this user.
    [ -e "$temp_dir" ] || command mkdir -m 700 -- "$temp_dir" 2>/dev/null
    if [ -L "$temp_dir" ] || [ ! -d "$temp_dir" ] || [ ! -O "$temp_dir" ] \
        || ! cd_file=$(command mktemp "$temp_dir/cd-XXXXXX" 2>/dev/null); then
        command git-wt "$@"
        return
    fi
    GIT_WT_CD_FILE=$cd_file command git-wt "$@" || rc=$?
    dir=$(<"$cd_file")
    command rm -f -- "$cd_file"
    if [ -n "$dir" ]; then
        builtin cd -- "$dir" || rc=$?
    fi
    return "$rc"
}

function git {
    if [ "${1-}" = wt ]; then
        shift
        git-wt "$@"
    else
        command git "$@"
    fi
}

# Short names, all defined as functions when nothing is named gw yet. Each entry of
# __git_wt_short is NAME:SUBCOMMAND; gw has no subcommand.
if ! command -v gw >/dev/null 2>&1; then
    __git_wt_short=(gw: gwa:add gwsw:switch gwh:home gwls:list gwrm:remove gwst:status)
    for __git_wt_entry in "${__git_wt_short[@]}"; do
        eval "function ${__git_wt_entry%%:*} { git-wt ${__git_wt_entry#*:} \"\$@\"; }"
    done
    unset __git_wt_entry
fi
