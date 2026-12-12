---
name: pr-loop
description: Use when the user asks to run a "PR loop" or process a queue of open pull requests or merge requests for review, verification, and integration decisions. Not for a single PR, recurring timed intervals, or working through tracked issues (use issue-loop).
---

# PR Loop

Thin entrypoint to `batch-loop` for reviewing, verifying, and deciding the outcome of a queue of open pull or merge requests.

1. Load the `batch-loop` skill and run its **PR** profile, including its Section 6 midpoint code trim and Section 7 per-item and end-of-loop cleanup steps.
2. When chained with issue delivery (e.g. `"issue loop then PR loop"`), run both stages under one `batch-loop` session so still-valid checks carry forward.
