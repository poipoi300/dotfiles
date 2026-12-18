+++
id = "alpha-vantage"
description = "Alpha Vantage market data API keys"
requires = []

[triggers]
exact = ["alpha vantage api key", "alphavantage api key"]
weak = ["alpha vantage key", "alpha vantage", "alphavantage", "alpha_vantage_api_key"]
+++

- Free keys come from the form at https://www.alphavantage.co/support/#api-key (25 requests a day) and cannot be listed or revoked; premium plans: support@alphavantage.co.
- Rotate: request a new key, switch consumers, and remove the old value from working trees. The leaked key stays usable by anyone, which on the free tier only costs its daily quota.
- No meaningful validity check. The key travels in the query string: keep those URLs out of logs. Env var by convention: `ALPHA_VANTAGE_API_KEY`.
