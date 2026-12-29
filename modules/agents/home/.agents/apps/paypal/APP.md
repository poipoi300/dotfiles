+++
id = "paypal"
description = "PayPal checkout from merchant sites"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["paypal", "paypal checkout"]
weak = ["pay with paypal"]
domains = ["www.paypal.com", "paypal.com"]
+++

- Merchant PayPal buttons open checkout in a popup window. The T3 browser panel exposes no popups, so that flow can't be finished there: pay by card on the merchant's own form instead, or use the `zen-browser` app, which drives popups. PayPal's sign-in is two steps (email, then password), which `zen.py fill` doesn't handle yet (`poipoi300/dotfiles#54`): start it with `--domain paypal.com` so the user's PayPal session comes along.
