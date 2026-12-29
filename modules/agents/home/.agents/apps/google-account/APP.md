+++
id = "google-account"
description = "Google Account OAuth grants, app passwords and sessions"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = [
    "google app password", "google app passwords", "gmail app password", "gmail app passwords", "oauth_creds.json",
    "google oauth grant", "google oauth grants", "google security checkup", "google account sessions", "myaccount.google.com",
]
weak = ["google account", "app password", "gemini cli login"]
domains = ["myaccount.google.com"]
+++

- OAuth grants (Gemini CLI's `~/.gemini/oauth_creds.json`, other apps): https://myaccount.google.com/permissions → remove. A local token can also be revoked with `POST https://oauth2.googleapis.com/revoke`, form field `token=` read from the file (revoking either token kills both). Gemini CLI's logout only deletes its local file.
- App passwords: https://myaccount.google.com/apppasswords → remove. Changing the account password revokes them all. There is no safe validity check.
- Sessions and devices: https://myaccount.google.com/device-activity. Review: https://myaccount.google.com/security-checkup.
