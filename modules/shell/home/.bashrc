. ~/.config/shell/env

# Agents and scripts stop here.
[[ $- == *i* ]] || return

# A person's terminal: continue in zsh. Typing `bash` in zsh still gives bash, and a command string
# (`bash -ic ...`) runs in bash.
if [[ -t 0 && -z $BASH_EXECUTION_STRING && $(ps -o comm= -p $PPID) != zsh ]] && command -v zsh >/dev/null; then
    if shopt -q login_shell; then exec zsh -l; else exec zsh; fi
fi

alias ls='ls --color=auto' grep='grep --color=auto'
PS1='[\u@\h \W]\$ '
