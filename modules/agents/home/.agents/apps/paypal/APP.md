+++
id = "paypal"
description = "PayPal checkout from merchant sites"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = ["paypal", "paypal checkout"]
weak = ["pay with paypal"]
domains = ["www.paypal.com", "paypal.com"]
+++

- **Payment priority for online purchases:** use **PayPal** first (via `zen-browser` with `--domain paypal.com` so popups and the user's PayPal session work without exposing credentials). Fall back to **Visa CC** (not Visa Debit) only when PayPal isn't offered or is blocked.
- **Never read card secrets into agent context or type them via T3 `preview_*`:** T3's browser panel has no Vaultwarden autofill and passes typed text through tool calls. When a checkout falls back to card in the T3 panel, fill cart and shipping, then hand off the Payment step to the user to enter the card directly.
- Merchant PayPal buttons open checkout in a popup window. The T3 browser panel exposes no popups, so that flow can't be finished there: use `zen-browser`, or fall back to card on the merchant's own form (handed off to the user in the T3 panel). PayPal's sign-in is two steps (email, then password), which `zen.py fill` doesn't handle yet (`poipoi300/dotfiles#54`): start it with `--domain paypal.com` so the user's PayPal session comes along.
