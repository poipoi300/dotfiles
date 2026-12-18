+++
id = "paypal"
description = "PayPal checkout from merchant sites"
requires = ["password-manager"]

[triggers]
exact = ["paypal", "paypal checkout"]
weak = ["pay with paypal"]
domains = ["www.paypal.com", "paypal.com"]
+++

- Merchant PayPal buttons open checkout in a popup window. The T3 browser panel exposes no popups, so that flow can't be finished there: pay by card on the merchant's own form instead, or use a browser that can drive popups.
