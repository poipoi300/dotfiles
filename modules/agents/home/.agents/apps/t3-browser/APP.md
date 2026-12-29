+++
id = "t3-browser"
description = "T3 Code's built-in browser panel (preview tools), for public pages and dev servers: limits and workarounds"

[triggers]
exact = ["t3 browser", "browser panel", "preview panel"]
tools = ["preview_open", "preview_navigate"]
+++

- **If the task needs one of the user's accounts** (orders, mail, messages, bills, settings, anything behind a sign-in), don't open the site here. Load the `zen-browser` app with `python3 -I -B ~/.agents/skills/apps/scripts/apps.py zen-browser` and start it with `--domain <site>`, which brings the user's own sign-in along. The user wants signed-in sites done there, and that overrides T3 Code's general advice to use `preview_*`. This panel has its own profile without the user's Zen sign-ins, and a password typed here goes to the agent's model provider.
- This panel is the right place for public pages and dev servers, when the user asks for it, when they have to act on the page themselves (a CAPTCHA, a passkey), and when the site's own playbook gives a route through it.
- `preview_snapshot` fails while the T3 window isn't visible. Use `preview_evaluate` to read the page, and `preview_act` with CSS selectors or `element.click()` from `preview_evaluate` to act.
- Tabs opened by an earlier session belong to it, and acting on or closing them fails with an agent mismatch. Open a new tab.
- Popup windows, such as PayPal checkout, are not exposed. Pick a flow that stays in the page.
- Cross-origin iframes, such as hosted card fields, take focus from a click at their position or from Tab. Type into them with one `press` per key.
- Downloads land in `~/.t3/userdata/server-browser/downloads/`. A `preview_open` of a download link can time out while the download still completes.
- No CLI or script can drive the panel: only the agent's own preview tools reach it. For scripted browsing or popups, use the `zen-browser` app.
- Anything typed with these tools passes through the agent's tool calls.
