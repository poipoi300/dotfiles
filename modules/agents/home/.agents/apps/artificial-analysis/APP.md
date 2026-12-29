+++
id = "artificial-analysis"
description = "Artificial Analysis data API keys"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["artificial analysis api key", "artificialanalysis api key"]
weak = ["artificial analysis key", "artificial analysis", "artificialanalysis"]
+++

- Keys: https://artificialanalysis.ai/api-key-management-redirect (organisation keys). Regenerating revokes the old key at once. No API or CLI.
- Calls send the key in `x-api-key`; the free tier allows 100 requests a day. Env var by convention: `ARTIFICIAL_ANALYSIS_API_KEY`.
- keyprobe doesn't check these keys: confirm on the key page.
