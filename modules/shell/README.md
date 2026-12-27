# shell

bash as the login shell, because agents use the account's shell (Codex reads nothing else), and zsh for
people: `.bashrc` continues into zsh in any interactive terminal. zsh has no framework: autosuggestions, syntax highlighting, extra
completions, fzf (Ctrl-R history, Ctrl-T files, Alt-C dirs), zoxide (`z`), starship prompt.
History lives in `~/.local/state/zsh/history`.

Environment for every shell lives in `~/.config/shell/env`.

`~/.bash_profile` runs `exec niri-session -l` for an interactive login on tty1, so the desktop starts
as a systemd user session (`~/.zprofile` does the same if zsh is the login shell). The `-l` matters:
without it niri-session re-execs `$SHELL -l` and loops forever. `test/` guards both files, and that
agent shells stay bash and never start a session.

arcus doesn't change login shells. Once, and only after `arcus apply` has put `.bash_profile` in place
(otherwise tty1 gives no desktop):
`sudo usermod -s /usr/bin/bash "$USER"`. Claude Code can also be told directly, with
`CLAUDE_CODE_SHELL=/usr/bin/bash` under `env` in its `settings.json`.

An agent that types into a persistent `bash -i` gets zsh too; `bash -c`, `-lc` and `-lic` stay bash.
