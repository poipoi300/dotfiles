# Offline System 1 routing evaluation

**Keep the deterministic router.** On 54 held-out synthetic turns, the latest-prompt gated candidate got 26 complete route sets right, versus 23 for the deterministic router. It missed 9 of 26 account labels versus 16, but it injected a wrong account on 3 turns versus 1 and injected full cards on 5 of 11 unrelated turns versus 3. Both arms injected some context on 6 of those 11 turns. The accuracy gain was 5.6 percentage points (paired 95% interval −5.6 to +16.7). The candidate missed the preregistered 10-point target and both full-card error limits. It added about 26 µs to warm p95 on this machine. The result applies to this classifier and fixture set. [Issue #12](https://github.com/poipoi300/dotfiles/issues/12)

## Reproduce

Run from the repository root with Python 3.11 or newer. The evaluation lives outside the deployed `home/` tree. It reads only the committed synthetic fixtures and the checked-in pure router functions.

```sh
(cd modules/agents/eval/router && sha256sum -c fixtures/SHA256SUMS)
python3 -I -B -m unittest discover -s modules/agents/eval/router
python3 -I -B modules/agents/eval/router/evaluate.py
```

The [frozen protocol](protocol.md) defines the decision rule, candidate and selection procedure. The split sizes were 36 training turns in 12 groups, 24 calibration turns in 8 groups, and 54 test turns in 18 groups. The sole fit per context is deterministic. Scenario variants stay in their own split. The router scored fictional apps, accounts, and an opted-in proofreading skill. The model scores prompt and path features. The production router loads and renders the synthetic cards. A replay after PR #38 merged switches the original app-only baseline to the new native skill path using the literal `proofread` trigger. Prompt texts, labels, split membership, and the decision rule stayed fixed. Each Stage 0 arm gained one additional exact match, and the recommendation stayed the same. [PR #38](https://github.com/poipoi300/dotfiles/pull/38)

## Accuracy

Exact matches require the complete set of app, account, and opted-in skill decisions. The app/account column ignores the skill decision. Micro precision and recall are shown as percentages. The 95% intervals are paired differences in exact-set accuracy from resampling the 18 test groups 2,000 times. A hint is reported separately because the downstream model's response is unobserved.

| Policy | Exact sets / 54 | App/account exact / 54 | Δ from deterministic (95% interval, pp) | App P/R | Account P/R | Skill P/R |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Deterministic | 23 (42.6%) | 27 | — | 90.0 / 60.0 | 90.9 / 38.5 | 100 / 33.3 |
| Gated, latest + cwd | 26 (48.1%) | 30 | +5.6 (−5.6, +16.7) | 87.8 / 80.0 | 85.0 / 65.4 | 100 / 33.3 |
| Always on, latest + cwd | 11 (20.4%) | 15 | −22.2 (−42.6, −1.9) | 78.9 / 66.7 | — / 0.0 | — / 0.0 |
| Gated, previous + latest + cwd | 23 (42.6%) | 27 | 0.0 (0.0, 0.0) | 90.0 / 60.0 | 82.4 / 53.8 | 100 / 33.3 |
| Always on, previous + latest + cwd | 11 (20.4%) | 12 | −22.2 (−46.3, +1.9) | 68.9 / 68.9 | — / 0.0 | — / 0.0 |

Undefined precision is shown as a dash. There were 45 app, 26 account and 6 skill gold labels. The majority comparator predicted the empty set and got 11/54 exact. Neither classifier added a skill prediction at its selected thresholds. The accepted skill cards in both gated arms came from Stage 0.

| Policy | Missed account labels / 26 | Wrong-account turns / 54 (affected groups / 18) | Unrelated turns with cards / hint only / any context (of 11) | Missing gold labels shown as hints |
| --- | ---: | ---: | ---: | ---: |
| Deterministic | 16 | 1 (1) | 3 / 3 / 6 | 19 |
| Gated, latest | 9 | 3 (2) | 5 / 1 / 6 | 7 |
| Always on, latest | 26 | 0 (0) | 6 / 0 / 6 | 0 |
| Gated, with previous | 12 | 3 (2) | 3 / 3 / 6 | 15 |
| Always on, with previous | 26 | 0 (0) | 7 / 0 / 7 | 0 |

The unrelated turns span five groups. The always-on arms avoided wrong-account cards by emitting no account cards. The gated history arm and deterministic router had identical exact outcomes on this sample. Its zero-width paired interval reflects those outcomes.

On calibration, the weak-or-unresolved gate could theoretically correct 8/24 turns and the unresolved-only gate 4/24 if an oracle knew the gold labels for each turn. These are gate reachability bounds. A classifier that sees only the latest prompt and working directory cannot distinguish two rows with identical inputs and different gold accounts. With the latest prompt, calibration chose weak-or-unresolved and a log-odds cutoff of −2. With history, it chose unresolved-only and the same cutoff. Both always-on arms chose +3. On test the latest gate ran on 27/54 turns and left 11 gold labels on skipped turns and 1 outside the eligible candidates on called turns. The history gate ran on 14/54 and left 28 on skipped turns and 1 outside candidates. These are counts of unreachable labels relative to available Stage 0 routes, including skills.

The authored scenario groups and exact normalized prompts are split-disjoint. Broader task families and the fixed target identities recur across splits, including dual-account mail requests. Two of the gated arm's three net exact gains came from the three-turn `explicit-both` group. A post-hoc sensitivity check excluding it leaves 24/51 exact for the latest gate and 23/51 for Stage 0. The full preregistered holdout remains the basis of the decision.

On the same test turns, adding one previous user turn reduced gated exact accuracy by 5.6 points (95% interval −16.7 to +5.6) and changed always-on exact accuracy by 0 points (−7.4 to +9.3). Among 9 turns with a prior turn, each arm corrected 0 and regressed 1. Among the 45 without one, the gated arm corrected 2 and regressed 4, and the always-on arm corrected 2 and regressed 1. Neither arm changed exact correctness in the three stale-context cases. These estimates compare separately trained and calibrated policies, so changes on prompts with no history are possible. This sample provides no evidence for adding a prior turn to this classifier.

## CPU latency and token estimates

Measured with Python 3.14.10 on Linux, on a single logical CPU of a Ryzen 9 9950X3D. Each p50 and p95 pools 1,350 warm in-process measurements (25 × 54 turns). The table uses the checkout run. Its repeat range gives the spread across the 25 individual p95s. An isolated snapshot with identical inputs reproduced all non-latency outputs. Its pooled baseline and latest-gated p95s were 87.5 and 132.0 µs, with individual repeat p95s reaching 2.1 and 2.2 ms, respectively. The timed path covers candidate selection or inference, dependency expansion, and rendering. Process startup, model fit, manifest loading, and hook state and logging are outside the measured path.

| Policy | p50 µs | p95 µs | Repeat p95 range µs |
| --- | ---: | ---: | ---: |
| Deterministic | 52.2 | 79.5 | 52.8–84.6 |
| Gated, latest | 66.4 | 105.3 | 71.1–116.3 |
| Always on, latest | 21.9 | 35.1 | 22.8–41.5 |
| Gated, with previous | 63.6 | 104.9 | 71.3–113.0 |
| Always on, with previous | 24.1 | 37.4 | 25.7–41.0 |

Main-model injection includes cards, dependencies, and hints that the renderer would emit in a fresh session. Hooks have since stopped pasting cards and only name them. A replay still measures pasted cards, without the dependencies the renderer now names, so it reports fewer main bytes. Live sessions can suppress cards and hints on later turns. Main-model user messages and the static instructions and skill list are common to all arms and excluded from the byte measurements. Remote input and output are the byte lengths of an illustrative compact JSON request and predicted-label response, including the label catalog in the request. Estimates use `ceil(UTF-8 bytes / 4)` per payload. Billed local System 1 tokens were zero in every arm.

| Policy | Calls / 54 | Main bytes / turn | Main token proxy / turn | Remote in/out bytes / call | Remote in/out token proxy / call | Remote in/out token proxy / turn |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Deterministic | 0 | 354.5 | 88.8 | — | — | 0 / 0 |
| Gated, latest | 27 | 419.4 | 105.0 | 378.9 / 16.8 | 95.1 / 4.4 | 47.6 / 2.2 |
| Always on, latest | 54 | 263.9 | 66.1 | 379.4 / 8.3 | 95.3 / 2.4 | 95.3 / 2.4 |
| Gated, with previous | 14 | 362.9 | 90.9 | 407.9 / 18.4 | 102.2 / 4.9 | 26.5 / 1.3 |
| Always on, with previous | 54 | 312.5 | 78.3 | 400.6 / 9.5 | 100.5 / 2.7 | 100.5 / 2.7 |

For per-turn costs, let `P` be the common static main prefix and `T` the estimated main turn tail. Price each as `tokens × ((1 − cache fraction) × uncached rate + cache fraction × cached rate)`. Allow separate cache fractions for `P` and `T`. For a remote classifier, add `call rate × (input tokens per call × effective System 1 input rate + output tokens per call × System 1 output rate)`. The effective input rate uses the same formula and its own cache fraction. For the local classifier this extra term is zero.

For illustration, measure cost in units of one uncached main input token. With a 4,000-token main prefix, a 0.1× main cache rate and a fully cached prefix with an uncached tail, the baseline is about 488.8 units and the latest gated local arm is 505.0. With no prefix hit these are 4,088.8 and 4,105.0. If half the tail tokens could reuse cache, the fully cached-prefix costs become 448.8 and 457.8. A hypothetical remote classifier at 0.2× for input and 0.8× for output adds about 11.3 units per turn for the latest gate with uncached inputs, or 7.0 if half its inputs use a 0.1× cache rate relative to its own uncached input price. Real payload framing, tokenizer counts, provider prices, and cache eligibility could change those figures.

## Open evidence for issue #12

Live calibration needs labeled, privacy-preserving aggregate evidence of correct and missed decisions. The repository log schema has no outcome labels or measured main-model hint uptake. The benchmark accessed no local logs. Provider-side tests are still needed to determine trigger-description reliability across Claude Code, Codex and Antigravity. The optional Codex trust-reminder question also remains open. This synthetic result supports keeping Stage 0 for now and leaves issue #12 open.
