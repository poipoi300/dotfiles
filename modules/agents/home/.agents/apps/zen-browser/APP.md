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

One private Zen window per task, on an invisible screen of its own (`start --headless`: no window at all). Set `ZEN_RUN_DIR` in each shell call to the session's own new folder, such as one in the task's scratch folder.

```sh
export ZEN_RUN_DIR=NEW_FOLDER
zen start --domain example.com      # brings the user's sign-in for that site; repeat --domain for more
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

- **Signed out after `start --domain`?** Use `fill`, with the id from `vw list --url URL`. If the site asks for the email first, `type` it and go on, then `fill` the password page.
- **A texted code or a passkey** is the user's: ask them to sign in to the site in their own Zen and start again (once `zen put` lands, SMS codes will go via `request_secret` `delivery: "file"`). If they can't, look for the same facts elsewhere, such as the site's mails.
- **After a `fill` timeout**, check the page before retrying: the form may have been submitted.
- Sites that rotate their session cookie can sign the user's own browser out.
