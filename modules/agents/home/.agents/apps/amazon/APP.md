+++
id = "amazon"
description = "Amazon store account (amazon.ca, amazon.com): order history, sign-in and its phone code"
requires = ["zen-browser", "password-manager"]

[triggers]
exact = [
    "amazon.ca", "amazon order", "amazon orders", "amazon order history", "amazon account", "amazon purchase",
    "amazon purchases", "amazon cart", "commande amazon", "commandes amazon", "compte amazon",
]
weak = ["amazon"]
domains = ["amazon.ca", "www.amazon.ca", "amazon.com", "www.amazon.com"]
+++

- Use the `zen-browser` app: `start --domain amazon.ca` (`amazon.com` for the US store, whose cookies are separate), then `open` `https://www.amazon.ca/your-orders/search?search=<url-encoded words>` to search past orders. If that lands on `/ap/signin`, the user isn't signed in to Amazon in Zen.
- Sign-in is two pages. On the first, `type` the vault item's user name into `#ap_email_login` and `click` `#ap_login_form input[type="submit"]`. Wait for `#ap_password`, then run `fill` with `--form 'form[name="signIn"]' --user-selector '#ap-credential-autofill-hint' --password-selector '#ap_password' --submit '#signInSubmit'`. The next page can take a few seconds to replace this one.
- A new browser then gets a code by text message (`/ap/cvf/`, field `#input-box-otp`). WhatsApp, on the same phone, is the only other way offered, and "try a different way" leads to customer service. Ask the user for the code once. If their phone isn't at hand, don't start another sign-in, which only sends another code.
- Order mails need no Amazon sign-in: search the user's mailbox for the item. Subjects cut item names short and name only the first item of an order (`Commandé : « ... » et 2 articles supplémentaires`), so finding nothing doesn't prove there was no order.
