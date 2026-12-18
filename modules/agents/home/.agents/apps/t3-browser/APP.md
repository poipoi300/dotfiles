+++
id = "t3-browser"
description = "T3 Code's built-in browser panel (preview tools): limits and workarounds"

[triggers]
exact = ["t3 browser", "browser panel", "preview panel"]
weak = ["preview_open", "preview_act", "preview_snapshot"]
+++

- `preview_snapshot` fails while the T3 window isn't visible. Use `preview_evaluate` to read the page, and `preview_act` with CSS selectors or `element.click()` from `preview_evaluate` to act.
- Tabs opened by an earlier session belong to it, and acting on or closing them fails with an agent mismatch. Open a new tab.
- Popup windows, such as PayPal checkout, are not exposed. Pick a flow that stays in the page.
- Cross-origin iframes, such as hosted card fields, take focus from a click at their position or from Tab. Type into them with one `press` per key.
- Downloads land in `~/.t3/userdata/server-browser/downloads/`. A `preview_open` of a download link can time out while the download still completes.
- No CLI or script can drive the panel: only the agent's own preview tools reach it. For scripted browsing, popups, or logins that keep the password out of the agent, use the `zen-browser` app.
- Anything typed with these tools passes through the agent's tool calls.
