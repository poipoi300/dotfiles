+++
id = "t3-browser"
description = "T3 Code's built-in browser panel (preview tools), for public pages and dev servers: limits and workarounds"
stop = """\
If this page needs one of the user's accounts (orders, mail, bills, anything behind a sign-in), use the `zen-browser` \
playbook instead: this panel has none of their sign-ins, and a password typed here goes to your model provider. \
The user wants this even where T3 Code says to use `preview_*`. \
For a public page, a page the user has to act on, or if they asked for this panel, repeat the call."""

[triggers]
exact = ["t3 browser", "browser panel", "preview panel"]
tools = ["preview_open", "preview_navigate"]
+++

- `preview_snapshot` fails while the T3 window isn't visible. Use `preview_evaluate` to read the page, and `preview_act` with CSS selectors or `element.click()` from `preview_evaluate` to act.
- Tabs opened by an earlier session belong to it, and acting on or closing them fails with an agent mismatch. Open a new tab.
- Popup windows, such as PayPal checkout, are not exposed. Pick a flow that stays in the page.
- Cross-origin iframes take focus from a click at their position or from Tab, then accept one `press` per key — never use this to type passwords or payment card details (those pass through tool calls to the model provider).
- Downloads land in `~/.t3/userdata/server-browser/downloads/`. A `preview_open` of a download link can time out while the download still completes.
- No CLI or script can drive the panel: only the agent's own preview tools reach it. For scripted browsing or popups, use the `zen-browser` app.
