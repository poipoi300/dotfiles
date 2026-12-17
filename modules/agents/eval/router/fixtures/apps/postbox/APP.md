+++
id = "postbox"
description = "Synthetic mail with separate Orchard and Quarry workspaces."
requires = ["reference"]

[triggers]
exact = ["Postbox"]
weak = ["mail", "inbox"]
domains = ["postbox.example"]
+++

Inspect the requested mailbox. Keep an Orchard item separate from a Quarry item and preserve the draft until its destination is confirmed.
