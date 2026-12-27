# Read by every zsh (login, interactive, scripts): keep it to environment only.
typeset -U path PATH
path=("$HOME/.local/bin" $path)
export EDITOR=micro VISUAL=micro

# Private CA behind the other machines' direct T3 Code addresses (t3-direct module). T3 Code's
# desktop app takes this from the login shell.
[[ -r ~/.config/t3-mesh-ca/root.crt ]] && export NODE_EXTRA_CA_CERTS=~/.config/t3-mesh-ca/root.crt
