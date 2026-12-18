+++
id = "cgtrader"
description = "CGTrader 3D model store: email-code sign-in, card checkout and downloads"
requires = ["password-manager"]

[triggers]
exact = ["cgtrader", "cgtrader.com"]
weak = ["3d model store", "buy a 3d model"]
domains = ["www.cgtrader.com", "cgtrader.com"]
+++

- Sign-in sends a one-time code by email instead of asking for a password: enter the address in `#sign-in-email`, then the code in the `#sign-in-code-*` boxes. The code expires after 5 minutes, so read the mail right away.
- Checkout runs on Braintree and adds sales tax at the last step. Its PayPal button opens a popup that the T3 browser panel can't reach, so pay by card in the page.
- Card fields are cross-origin Braintree iframes: focus each by clicking its position or with Tab, then type one `press` per key, since `type` needs a locator inside the frame.
- The model page's download button can fail with "minor issue with your download link". The order's file links (`/items/<item>/download-direct/<file>/<token>?order_id=<order>`) still work; opening one in the T3 panel saves the file under `~/.t3/userdata/server-browser/downloads/`, even when the tool call times out first.
- Downloaded archives are untrusted: extract them into their own empty directory.
