# bash is the login shell, because agents take theirs from the account. Terminals opened by a
# person continue into zsh (.bashrc).
. ~/.config/shell/env

# On tty1, start the niri session (systemd user session, so DMS, the dock and other user services
# get WAYLAND_DISPLAY). Only for a person logging in: an agent's `bash -lc` inherits XDG_VTNR=1.
if [[ $- == *i* && -t 0 && -z $BASH_EXECUTION_STRING && -z $WAYLAND_DISPLAY && $XDG_VTNR == 1 ]] &&
    command -v niri-session >/dev/null; then
    # -l: we already are a login shell. Without it niri-session re-execs `$SHELL -l`.
    exec niri-session -l
fi

. ~/.bashrc
