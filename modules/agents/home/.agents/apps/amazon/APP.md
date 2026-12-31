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

```sh
export ZEN_RUN_DIR=NEW_FOLDER
zen start --profile amazon.ca          # amazon.com is a separate store with its own cookies
zen open 'https://www.amazon.ca/your-orders/search?search=WORDS' && zen text    # WORDS url-encoded
# Landed on /ap/signin: not signed in to Amazon in Zen. USER and ITEM_ID come from `vw list --url https://www.amazon.ca`.
zen type '#ap_email_login' USER && zen click '#ap_login_form input[type="submit"]' && zen wait --selector '#ap_password'
zen fill ITEM_ID --form 'form[name="signIn"]' --user-selector '#ap-credential-autofill-hint' --password-selector '#ap_password' --submit '#signInSubmit'
```

- The page after `fill` can take a few seconds. A new browser then gets a code by text message (`/ap/cvf/`, field `#input-box-otp`); the only other way offered is WhatsApp on the same phone, and "try a different way" leads to customer service. Ask for the code once. If the user's phone isn't at hand, don't start another sign-in, which only sends another code.
- Order mails need no Amazon sign-in: search the user's mailbox for the item. Subjects cut item names short and name only the first item of an order (`Commandé : « ... » et 2 articles supplémentaires`), so finding nothing doesn't prove there was no order.
