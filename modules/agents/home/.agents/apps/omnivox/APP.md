+++
id = "omnivox"
description = "Quebec college Omnivox portal metadata and account rules"
requires = ["password-manager"]

[triggers]
exact = ["omnivox"]
weak = ["school", "homework", "assignment", "devoir", "remise", "tp", "lea", "mio", "cours"]
domains = [".omnivox.ca"]

[account_defaults]
preferences = [
    "When the user explicitly asks to submit a file on an already authenticated session, assume it is already verified; submit immediately without asking for re-confirmation and save/report the confirmation receipt.",
]
procedures = [
    "Complete sign-in manually until scripted authentication is enabled in poipoi300/dotfiles#14; never attempt to solve or bypass reCAPTCHA or 2FA gates.",
]

[account_defaults.settings]
login_path = "/Login/Account/Login"
form_selector = "#formLogin"
role_selector = "a.role[data-type-utilisateur='Etudiant']"
user_selector = "#Identifiant"
password_selector = "#Password"
submit_selector = "#formLogin button[type='submit']"
error_selector = ".msg-erreur"
+++

## Facts

- Each college tenant lives under `accounts/<account-id>.toml`, inheriting the shared preferences, procedures, and verified public login-form settings declared above.
- Manual sign-in is the current authentication path. The public login control includes a reCAPTCHA trigger class. Hand off to the user if an active reCAPTCHA or MFA challenge appears.
- Offline fixtures cover fixed status messages and private synthetic state files. Issue `poipoi300/dotfiles#14` tracks the live evidence still needed for automation: a positive signed-in selector or a documented challenge handoff, and verified Léa controls and submission receipts.

## Scripts

| Action | Command |
| --- | --- |
| List configured accounts merged with shared defaults (JSON, omits usernames) | `python3 -I -B ~/.agents/apps/omnivox/scripts/omnivox.py accounts` |
