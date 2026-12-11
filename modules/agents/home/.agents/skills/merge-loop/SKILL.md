---
name: merge-loop
description: Use when the user asks to run a "merge loop" or process a queue of open pull requests or merge requests for integration decisions. Not for merging a single PR, recurring timed intervals, or creating PRs from tracked issues (use issue-loop).
---

# Merge Loop

Thin entrypoint to `batch-loop` for reviewing, verifying, and integrating a queue of open pull or merge requests.

1. Load the `batch-loop` skill and run its **Merge** profile, including its Section 6 per-item and end-of-loop cleanup steps.
2. When chained with issue delivery (e.g. `"issue loop then merge loop"`), run both stages under one `batch-loop` session so still-valid checks carry forward.
