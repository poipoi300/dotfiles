---
name: issue-loop
description: Use when the user asks to run an "issue loop" or work through a queue or milestone of tracked issues to produce open pull requests without merging. Not for delivering a single issue (use full-stop), recurring timed intervals, or processing open PRs (use merge-loop).
---

# Issue Loop

Thin entrypoint to `batch-loop` for turning a queue of tracked issues into open pull requests without merging them.

1. Load the `batch-loop` skill and run its **Issue** profile.
2. When chained into merging (e.g. `"issue loop then merge loop"`), run both stages under one `batch-loop` session so still-valid checks carry forward.
