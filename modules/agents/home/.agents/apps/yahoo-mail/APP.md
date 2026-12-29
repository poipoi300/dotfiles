+++
id = "yahoo-mail"
description = "Yahoo Mail sign-in, phone verification and reading mail in a browser"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["yahoo mail", "yahoo account", "login.yahoo.com", "mail.yahoo.com"]
weak = ["yahoo", "ymail"]
domains = ["login.yahoo.com", "mail.yahoo.com"]
+++

- If the user is signed in to Yahoo in Zen, `zen.py start --domain yahoo.com --domain yahoo.ca`, then `open` https://mail.yahoo.com, is signed in with no code to ask for. Search with `https://mail.yahoo.com/n/search/keyword=<url-encoded words>`, then read the results with `text`.
- Sign-in at https://login.yahoo.com asks for the user name, then the password. It may then ask to confirm a phone shown with only a few digits visible, by typing the digits it hides. The full number is on the vault's Identity item.
- The SMS code arrives on the user's phone, so ask for it. The page splits it over six boxes, `#verify-code-0` to `#verify-code-5`; typing the whole code into the first box fills them all. Tick `#rememberTSVSession` to skip the code next time.
- Message rows are `[data-test-id="message-list-item"]`. In the T3 browser panel, open one with `element.click()` from `preview_evaluate`, then read the body from the page text; pointer clicks on the list can miss while the T3 window is hidden.
