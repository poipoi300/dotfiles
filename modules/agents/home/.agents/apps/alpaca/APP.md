+++
id = "alpaca"
description = "Alpaca brokerage API keys (paper and live)"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["alpaca api key", "alpaca api keys", "app.alpaca.markets"]
weak = ["alpaca key", "alpaca keys", "alpaca markets", "alpaca paper", "apca_api_key_id", "alpaca_api_key"]
domains = ["app.alpaca.markets"]
+++

- Keys: Alpaca dashboard → API Keys → Regenerate (switch the dashboard to Paper for paper keys). Regenerating invalidates the old pair; the secret is shown once. Paper and live keys are separate. Never rotate with the paper account Reset. No API for keys.
- Check a pair: `GET https://paper-api.alpaca.markets/v2/account` or `https://api.alpaca.markets/v2/account` with headers `APCA-API-KEY-ID` and `APCA-API-SECRET-KEY` (200 live); keyprobe sends a key id with the secrets beside it (same file and commit) that are named as Alpaca's (`ALPACA_…`, `APCA_…`) or, when alone, a neutral `API_SECRET_KEY`-style name; others are never sent. Live if any works; dead only if every candidate was tried and rejected. A secret without its key id is reported `unknown`: regenerate the pair.
- Env vars: `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` (SDKs), or `ALPACA_API_KEY` and `ALPACA_SECRET_KEY`.
- A live key can trade a funded account: rotate it first and review account activity.
