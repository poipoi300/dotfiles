+++
id = "omnivox"
description = "Quebec college Omnivox portal metadata and account rules"
requires = ["vaultwarden"]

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
- Manual sign-in is the current authentication path. Scripted headless login (including a verified signed-in marker, live reCAPTCHA/MFA handling, and post-login Léa automation) is tracked in `poipoi300/dotfiles#14`.
- The public login submit control includes a reCAPTCHA trigger class; headless runs may require interactive human sign-in even after scripted login is added.

## Scripts

| Action | Command |
| --- | --- |
| List configured accounts merged with shared defaults (JSON, omits usernames) | `python3 -I -B ~/.agents/apps/omnivox/scripts/omnivox.py accounts` |
