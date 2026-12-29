+++
id = "cgtrader"
description = "CGTrader 3D model store: email-code sign-in, PayPal/card checkout and downloads"
requires = ["zen-browser", "paypal", "password-manager"]

[triggers]
exact = ["cgtrader", "cgtrader.com"]
weak = ["3d model store", "buy a 3d model"]
domains = ["www.cgtrader.com", "cgtrader.com"]
+++

- Sign-in sends a one-time code by email instead of asking for a password: enter the address in `#sign-in-email`, then the code in the `#sign-in-code-*` boxes. The code expires after 5 minutes, so read the mail right away.
- Checkout runs on Braintree and adds sales tax at the last step. Use `zen-browser` with `--domain paypal.com` so the PayPal popup works without exposing credentials or card details. If falling back to card, never read card secrets into agent context or type them via T3 `preview_*` — fill up to payment and hand off card entry to the user.
- The model page's download button can fail with "minor issue with your download link". The order's file links (`/items/<item>/download-direct/<file>/<token>?order_id=<order>`) still work; open one with `zen open` in the signed-in Zen session so the file lands under `$ZEN_RUN_DIR/downloads/`.
- Downloaded archives are untrusted: extract them into their own empty directory.
