# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

# shellcheck shell=bash
# Bash tab completion for git-wt, printed by `git-wt shell-init bash`.
# Works on bash 3.2 and newer.

# Completes `git-wt ...`.
function _git_wt_completion {
    local words cword
    __git_wt_words
    __git_wt_complete 0 ""
}

# git's bash completion calls this for `git ... wt ...`. That completion is set to
# add no space after a candidate, so each candidate here ends with one.
function _git_wt {
    local words cword i=1
    __git_wt_words
    while [ "$i" -lt "$cword" ] && [ "${words[i]}" != wt ]; do
        i=$((i + 1))
    done
    __git_wt_complete "$i" " "
}

# Completes the short names as the git-wt commands they run. A short name the rc
# file turned into an alias gets bash's default completion.
function __git_wt_short_completion {
    local words cword entry subcommand=
    __git_wt_words
    if alias -- "${words[0]}" >/dev/null 2>&1; then
        compopt -o bashdefault -o default 2>/dev/null
        return 0
    fi
    for entry in "${__git_wt_short[@]}"; do
        case $entry in
            "${words[0]}":*) subcommand=${entry#*:} ;;
        esac
    done
    words=(git-wt ${subcommand:+"$subcommand"} "${words[@]:1:cword-1}" "${words[cword]}")
    cword=$((${#words[@]} - 1))
    __git_wt_complete 0 ""
}

# Sets words and cword from COMP_WORDS up to the cursor, joining back the words
# bash split at characters such as : = @ with no space between them, as in a URL.
function __git_wt_words {
    local i=0 line=${COMP_LINE:0:COMP_POINT} rest
    words=()
    cword=-1
    while [ "$i" -le "$COMP_CWORD" ]; do
        rest=${line#"${line%%[![:space:]]*}"}
        if [ "$cword" -lt 0 ] || [ "$rest" != "$line" ]; then
            cword=$((cword + 1))
            words[cword]=''
        fi
        words[cword]=${words[cword]}${COMP_WORDS[i]}
        line=${rest#"${COMP_WORDS[i]}"}
        i=$((i + 1))
    done
}

# Fills COMPREPLY for words[$1..cword], appending $2 to each candidate.
function __git_wt_complete {
    local suffix=$2 cur=${words[cword]} joined response line
    # bash replaces only the part of the word after its last : = or @.
    joined=${cur%"${COMP_WORDS[COMP_CWORD]}"}
    response=$(__git_wt_ask "$1")
    COMPREPLY=()
    while IFS='' read -r line; do
        case $line in
            plain,*)
                line=${line#plain,}
                COMPREPLY+=("${line#"$joined"}$suffix")
                ;;
            dir,*)
                __git_wt_dirs "$cur"
                return 0
                ;;
        esac
    done <<<"$response"
    if [ ${#COMPREPLY[@]} -eq 0 ]; then
        # No candidates: no file names either.
        compopt +o default +o bashdefault 2>/dev/null
    fi
    compopt -o nosort 2>/dev/null
    return 0
}

# Prints git-wt's completions for words[$1..cword], run from the directories
# git's -C options name. Runs in a subshell.
function __git_wt_ask {
    local IFS=' ' comp_words comp_cword dir
    # The word at the cursor is appended on its own: bash 3.2 expands an empty
    # array element in a slice to a stray \177 byte.
    comp_words="${words[*]:$1:cword-$1} ${words[cword]}"
    comp_cword=$((cword - $1))
    set -- ${__git_C_args+"${__git_C_args[@]}"}
    while [ $# -ge 2 ]; do
        dir=$2
        case $dir in
            \~ | \~/*) dir=$HOME${dir#\~} ;;
        esac
        CDPATH='' builtin cd -- "$dir" >/dev/null 2>&1 || return
        shift 2
    done
    COMP_WORDS=$comp_words COMP_CWORD=$comp_cword \
        _GIT_WT_COMPLETE=bash_complete command git-wt 2>/dev/null
}

# Fills COMPREPLY with the directories that complete $1, as file names.
function __git_wt_dirs {
    local path
    while IFS='' read -r path; do
        if [ -n "$path" ]; then
            COMPREPLY+=("$path")
        fi
    done <<<"$(compgen -d -- "$1")"
    compopt -o filenames +o nospace 2>/dev/null \
        || compgen -f /non-existing-dir/ >/dev/null
}

complete -F _git_wt_completion git-wt
if [ -n "${__git_wt_short-}" ]; then
    complete -F __git_wt_short_completion "${__git_wt_short[@]%%:*}"
fi
