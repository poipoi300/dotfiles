+++
id = "ollama"
description = "Ollama.com API keys and device keys"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["ollama device key", "ollama.com/settings"]
weak = ["ollama api key", "ollama signin", "ollama account", "ollama cloud", "ollama_api_key"]
+++

- Keys: https://ollama.com/settings/keys lists API keys and the device keys of signed-in machines; the trash icon revokes. No API for this; API keys don't expire.
- `OLLAMA_API_KEY` (Bearer) authenticates calls to `https://ollama.com/api`; the local server on port 11434 needs no key. No documented validity check.
- Device key: `ollama signin` registers `~/.ollama/id_ed25519.pub` (the system service's key is in its home: `/usr/share/ollama/.ollama/` per Ollama's docs, `/var/lib/ollama/.ollama/` on Arch; `systemctl cat ollama` shows which). Rotate: remove it on the Keys page, delete the local key pair, run `ollama signin` (the user finishes it in the browser). Local models keep working.
