#!/bin/sh
# bash is the login shell: a person's tty1 login starts niri, other terminals become zsh, and
# agent shells stay bash even when they inherit XDG_VTNR=1 without a display.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
command -v script >/dev/null && command -v zsh >/dev/null || { echo "SKIP: needs script and zsh"; exit 0; }
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/bin" "$tmp/home/.config"
cp -r "$here/../home/.config/shell" "$tmp/home/.config/"
cp "$here/../home/.bash_profile" "$here/../home/.bashrc" "$here/../home/.zshenv" "$tmp/home/"
printf '#!/bin/sh\necho "NIRI $*"\n' > "$tmp/bin/niri-session"
chmod +x "$tmp/bin/niri-session"
# In zsh, report and leave.
echo 'echo "ZSH login=$options[login]"; exit' > "$tmp/home/.zshrc"
fail=0
clean() { env -i HOME="$tmp/home" TERM=dumb SHELL=/usr/bin/bash PATH="$tmp/bin:/usr/bin" "$@"; }
check() { # name, expected, actual
    if printf '%s' "$3" | grep -qF "$2"; then echo "PASS: $1"; else echo "FAIL: $1: wanted '$2', got '$3'"; fail=1; fi
}
cd "$tmp/home"
who='readlink /proc/$$/exe; :'
check "tty1 login starts niri" "NIRI -l" "$(clean XDG_VTNR=1 timeout 10 script -qec 'bash -l' /dev/null </dev/null)"
check "other login becomes zsh" "ZSH login=on" "$(clean timeout 10 script -qec 'bash -l' /dev/null </dev/null)"
check "terminal becomes zsh" "ZSH login=off" "$(clean timeout 10 script -qec 'bash' /dev/null </dev/null)"
check "agent login shell stays bash" "/bash" "$(clean XDG_VTNR=1 bash -lc "$who" </dev/null)"
check "agent login shell on a pty stays bash" "/bash" "$(clean XDG_VTNR=1 timeout 10 script -qec "bash -lc '$who'" /dev/null </dev/null)"
check "interactive command string stays bash" "/bash" "$(clean XDG_VTNR=1 timeout 10 script -qec "bash -lic '$who'" /dev/null </dev/null)"
check "environment reaches agents" "$tmp/home/.local/bin" "$(clean bash -lc 'echo $PATH')"
check "environment reaches zsh" "micro" "$(clean zsh -c 'echo $EDITOR')"
exit $fail
