+++
id = "hugging-face"
description = "Hugging Face access tokens"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["hugging face access token", "hugging face access tokens", "huggingface.co/settings/tokens"]
weak = ["hugging face token", "huggingface token", "hf token", "hf auth", "hf_token"]
+++

- Tokens: https://huggingface.co/settings/tokens (Manage → refresh rotates the value, delete removes it). Prefer fine-grained read-only: https://huggingface.co/settings/tokens/new?tokenType=fineGrained&preset=read-only.
- Local: `HF_TOKEN` overrides the stored token at `$HF_HOME/token` (default `~/.cache/huggingface/token`); `hf auth login` prompts for the token (never pass `--token`); `hf auth whoami|list|switch`.
- Check a token: `GET https://huggingface.co/api/whoami-v2` with `Authorization: Bearer` (200 live, 401 dead); keyprobe does this.
- Anyone can revoke a leaked token by value without signing in: `POST https://huggingface.co/api/credentials/revoke` with JSON `{"credentials": ["<token>"]}` read from a file (`hf auth revoke` takes it as an argument: avoid). It answers 202 either way, so confirm with keyprobe.
