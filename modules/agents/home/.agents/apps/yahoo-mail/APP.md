+++
id = "yahoo-mail"
description = "Yahoo Mail sign-in, phone verification and reading mail in a browser"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["yahoo mail", "yahoo account", "login.yahoo.com", "mail.yahoo.com"]
weak = ["yahoo", "ymail"]
domains = ["login.yahoo.com", "mail.yahoo.com"]
+++

```sh
export ZEN_RUN_DIR=NEW_FOLDER
zen start --domain yahoo.com --domain yahoo.ca     # signed in, with no code to ask for, if the user is in Zen
zen open 'https://mail.yahoo.com/n/search/keyword=WORDS' && zen text    # WORDS url-encoded
```

- Sign-in at https://login.yahoo.com asks for the user name, then the password (two-step: see `zen-browser` and `app-scripts`). It may then ask to confirm hidden digits of the user's phone number; don't read personal phone numbers into agent context — hand that step to the user until `zen put` covers identity fields.
- The SMS code arrives on the user's phone: until `zen put` supports `file:` refs, let the user sign in to Yahoo Mail in their own Zen and re-start with `--domain yahoo.com` (or enter that step directly). Tick `#rememberTSVSession` to skip the code next time.
- Message rows are `[data-test-id="message-list-item"]`. Open one with `zen click '[data-test-id="message-list-item"]'` (or a narrower selector) and read the body with `zen text`.
