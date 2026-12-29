+++
id = "zen-browser"
description = "Sites where the user has an account: a private GUI Zen (in isolated Sway) with their own sign-in or a vault login the agent never sees, plus popups and downloads"
requires = ["password-manager"]

[triggers]
exact = ["headless zen", "scripted browser", "zen.py", "browser popup"]
weak = [
    "popup window", "scripted login", "headless browser", "logged in", "my account", "my orders", "order history",
    "my mail", "my emails", "my inbox", "my cookies",
]
binaries = ["zen-bin"]
+++

Isolation, cleanup, size caps and how cookies are copied: [REFERENCE.md](REFERENCE.md) (`~/.agents/apps/zen-browser/REFERENCE.md`).

## Facts

- `zen.py` runs one private GUI Zen per task inside an isolated headless Sway compositor (never on the user's screen; pass `--headless` to skip Sway). Use it for every site where the task needs the user's account, and for what the T3 browser panel can't do: popups (PayPal checkout) and shell scripts.
- **Getting signed in**, in this order:
  1. `start --domain <site>`, then `open` the page that needs the account. If the user is signed in to the site in Zen, so is this session.
  2. If it lands on a sign-in page, use `fill` with the site's vault item.
  3. If the site then wants something only the user has (a texted code, a passkey), ask for the code once, or ask the user to sign in to the site in their own Zen and start again from step 1.
  4. If they can't, look for the same facts elsewhere, such as the site's mails in the user's mailbox.
- Name a new or empty **run directory** per session, such as one in the task's scratch folder. It holds `downloads/`, `screenshots/`, `zen.log` and `session.json`, all private to the user. Every other command takes the same `--run-dir`.
- **Cookies:** `start --domain example.com` copies the user's cookies for that domain and its subdomains from Zen's default profile (or `--source-profile`). Without `--domain` the browser starts signed out of everything.
  - Cookies saved in a Zen container work too: for each domain, `start` copies only the container it was last used in, or the pages outside containers. To use another account, the user opens the site in its container first.
  - Pass the site's registrable domain. Only common shared suffixes (`co.uk`, `github.io`, ...) are refused: no public suffix list ships here.
  - Session cookies (no expiry) can't be copied, so sites that sign in with them start signed out.
  - Sites that rotate their session cookie can sign the user's own browser out.
- **Output:** each command prints one JSON object. Addresses are printed without credentials, query values or fragments; paths stay. Nothing prints cookies or field values, and there is no command to run page scripts. A malformed CSS selector fails at once with `invalid_selector`.
- **Popups:** `contexts` lists open pages; popups have `"popup": true`. Page commands act on the page last opened unless given `--context <id>`. `click` sends a real pointer click, so popup blockers let it open windows.
- **`fill`** signs in with a vault item's user name and password, read through `vw.py`'s checks (`fill_login`) in the calling process, whose environment reaches `rbw-agent` as `vw.py` requires. It fills only a page that is:
  - a top-level page whose address, without a `#` fragment, the item is saved for, as with `git-credential`;
  - one form holding the user name field (text or email), the password field and a submit button, posting to the same HTTPS origin.
- For a two-step sign-in (email page, then password page), `type` the user name on the first page; `fill` then works on the second if its form also holds the user name, as Amazon's does. Password pages without it and script-only forms don't match (`poipoi300/dotfiles#54`).
- After a `timeout` from `fill`, check the page before retrying: the form may have been submitted.
- `type` sets a text field's value from the command line, so the text passes through the agent: never use it for passwords. Codes from `vw.py get --field totp` are fine.
- `stop` when done: it deletes the profile. A session also ends by itself after 30 idle minutes, 4 hours in all, or past its size cap (`size_cap`).
- Downloads land in `downloads/`, named by the site. `open` on a download link returns once it starts; a file still being written has a `.part` twin.

## Scripts

All commands are `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py <command> --run-dir DIR ...`; page commands also take `--context ID`.

| Action | Command |
| --- | --- |
| Start a session, with one site's cookies | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py start --run-dir DIR [--domain example.com ...] [--source-profile PATH] [--headless] [--cap-mb N] [--idle-minutes N] [--max-minutes N]` |
| Open a page and wait for it to load | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py open --run-dir DIR URL` |
| Read the page's text, or one element's | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py text --run-dir DIR [--selector CSS] [--max-chars N]` |
| List forms, fields and buttons with selectors | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py inputs --run-dir DIR` |
| Click one element | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py click --run-dir DIR CSS` |
| Set a text field (never a secret) | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py type --run-dir DIR CSS TEXT` |
| Choose a `<select>` option by value or label | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py select --run-dir DIR CSS VALUE` |
| Wait for an element or an address | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py wait --run-dir DIR (--selector CSS \| --url-prefix URL) [--timeout S]` |
| List pages and popups | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py contexts --run-dir DIR` |
| Save a screenshot | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py screenshot --run-dir DIR` |
| Sign in from a vault item | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py fill --run-dir DIR ITEM_ID --form CSS --user-selector CSS --password-selector CSS --submit CSS` |
| Report age and sizes | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py status --run-dir DIR` |
| Stop and delete the profile | `python3 -I -B ~/.agents/apps/zen-browser/scripts/zen.py stop --run-dir DIR` |
