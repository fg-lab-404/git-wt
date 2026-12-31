# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

# Zsh tab completion for git-wt, printed by `git-wt shell-init zsh`.

# __git_wt_complete DIR WORD...: completes the last WORD of a git-wt command line,
# running git-wt from DIR when it is not empty. The first WORD is the program name.
function __git_wt_complete {
    local dir=$1 type key descr ret=1
    local -a completions described
    shift
    # zsh calls the completer again for each matcher-list entry and on the TAB that
    # starts menu completion; git-wt answers the same each time, so reuse it.
    if [[ $__git_wt_asked != "$dir $*" ]] \
        || { (( ${_matcher_num:-1} == 1 )) && [[ -z $compstate[old_list] ]]; }; then
        typeset -g __git_wt_asked="$dir $*"
        typeset -ga __git_wt_answer
        __git_wt_answer=("${(@f)$(
            if [[ -n $dir ]]; then builtin cd -q -- "$dir" 2>/dev/null || exit; fi
            COMP_WORDS="$*" COMP_CWORD=$(( $# - 1 )) _GIT_WT_COMPLETE=zsh_complete \
                command git-wt 2>/dev/null
        )}")
    fi
    for type key descr in "${__git_wt_answer[@]}"; do
        case $type in
            (plain)
                if [[ $descr == _ ]]; then completions+=("$key")
                else described+=("$key:$descr"); fi ;;
            (dir) _path_files -/ && ret=0 ;;
        esac
    done
    (( $#described )) && _describe -V unsorted described -U && ret=0
    (( $#completions )) && compadd -U -V unsorted -a completions && ret=0
    return ret
}
# Completes `git-wt ...`.
function _git_wt_completion {
    __git_wt_complete "" "${(@)words[1,CURRENT]}"
}
# zsh's own git completion calls this for `git ... wt ...`, with words starting
# at wt; a `git -C DIR` is in opt_args.
function _git-wt {
    local dir=
    (( $+opt_args[-C] )) && dir=${~${(Q)${(Q)opt_args[-C]}}}
    __git_wt_complete "$dir" "${(@)words[1,CURRENT]}"
}
# git's own git-completion.zsh calls this in ksh emulation, with the whole line in
# words, the cursor's word in cur, and the index of the word before it in cword.
function _git_wt {
    emulate -L zsh
    setopt localoptions "${_comp_options[@]}"
    __git_wt_complete "" "${(@)words[${words[(i)wt]},cword]}" "$cur"
    # Tells git's completion that git-wt answered, even with no candidates.
    _ret=0
}
# Completes the short names as the git-wt commands they run. A short name the rc
# file turned into an alias, left unexpanded under complete_aliases, gets default
# completion.
function __git_wt_short_completion {
    local subcommand=${${(M)__git_wt_short:#${words[1]}:*}#*:}
    if (( $+aliases[${words[1]}] )); then
        _default
        return
    fi
    __git_wt_complete "" git-wt ${subcommand:+$subcommand} "${(@)words[2,CURRENT]}"
}
# Registers completion for git-wt and the short names.
function __git_wt_register {
    compdef _git_wt_completion git-wt
    if (( ${+__git_wt_short} )); then
        compdef __git_wt_short_completion ${__git_wt_short%%:*}
    fi
}
if (( $+functions[compdef] )); then
    __git_wt_register
else
    # compinit has not run yet: register at the first prompt after it has.
    function __git_wt_compdef {
        (( $+functions[compdef] )) || return 0
        add-zsh-hook -d precmd __git_wt_compdef
        unfunction __git_wt_compdef
        __git_wt_register
    }
    autoload -Uz add-zsh-hook && add-zsh-hook precmd __git_wt_compdef
fi
# Lists wt among git's commands for `git w<TAB>`.
() {
    local -a user_commands
    zstyle -a ':completion:*:*:git:*' user-commands user_commands
    (( ${user_commands[(I)wt(|:*)]} )) \
        || zstyle ':completion:*:*:git:*' user-commands "${user_commands[@]}" \
            'wt:manage git worktrees in a fixed project layout'
}
