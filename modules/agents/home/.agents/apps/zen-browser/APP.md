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

Details: `~/.agents/apps/zen-browser/REFERENCE.md`.

For account work, reuse the agent profile named after the app playbook (otherwise the site’s main domain). Add a stable account alias for multiple accounts. Never use emails or IDs. All agents on this machine share these profiles, one run per profile at a time. If busy, wait for the owner to finish. Use a fresh ZEN_RUN_DIR per run. Use plain `zen start` for disposable tests.

```sh
export ZEN_RUN_DIR=NEW_FOLDER
zen start --profile example.com    # reuse Zen’s persistent site data, even with --headless
zen open URL && zen text            # go to a page and read it; one part: --selector CSS
zen inputs                          # forms, fields and buttons, with their selectors
zen type CSS TEXT && zen click CSS  # never a password: the text passes through you
zen select CSS VALUE                # pick from a drop-down, by value or label
zen wait --selector CSS             # or --url-prefix URL; --timeout SECONDS
zen fill ITEM_ID --form CSS --user-selector CSS --password-selector CSS --submit CSS  # sign in from the vault
zen contexts                        # pages and popups; act on one with --context ID
zen screenshot                      # saved in screenshots/; the site's downloads land in downloads/
zen stop                            # stops the browser and prunes zen.log and screenshots/ (--keep-artifacts keeps them)
```

- Check sign-in before filling. Use the matching item from `vw list --url URL`. After a timeout, check the page before retrying. Let the user complete any required verification privately.
- Keep named profiles separate from desktop cookie imports. A site can still expire a login. Stop the run normally so Zen saves its data.
