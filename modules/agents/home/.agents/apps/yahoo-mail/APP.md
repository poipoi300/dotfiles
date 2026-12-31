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
zen start --profile yahoo-mail
zen open 'https://mail.yahoo.com/n/search/keyword=WORDS' && zen text    # WORDS url-encoded
```

- Sign-in at https://login.yahoo.com asks for the user name, then the password (two-step: see `zen-browser` and `app-scripts`). It may then ask to confirm hidden digits of the user's phone number; don't read personal phone numbers into agent context — hand that step to the user until `zen put` covers identity fields.
- If Yahoo requires SMS and no private input is available, have the user verify in their own Zen. Use the existing disposable desktop sign-in workflow for that run. The separate agent profile will not inherit desktop verification.
- Message rows are `[data-test-id="message-list-item"]`. Open one with `zen click '[data-test-id="message-list-item"]'` (or a narrower selector) and read the body with `zen text`.
