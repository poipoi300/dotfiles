# System 1 routing evaluation protocol

This is an offline evaluation for issue #12. Compare full routing decisions from the current prompt router with a small candidate on synthetic data. Use a multi-label Bernoulli naive Bayes classifier with Laplace smoothing, using normalized word presence from the latest user prompt and `cwd`. A second model adds one previous user turn in its own feature namespace. Fit both on `train.jsonl` only. The classifier uses no trigger rules, assistant messages, network service, GPU, or third-party package.

## Arms and selection

- **Deterministic** runs the production pure selector, dependency expansion, and renderer on the fixture manifests with a fresh session. Binary evidence belongs to the tool hook and falls outside this prompt benchmark.
- **Gated** runs the deterministic arm first. The calibration choices are to call the classifier on weak decisions and unresolved account hints, or on unresolved account hints alone. Resolved exact routes stand. An unresolved exact account can only be added from the hints for its app. A weak app hint permits its app or either account, and a weak account hint permits that account or its app. The single opted-in skill is eligible whenever the classifier runs. Baseline hints stand on abstention and covered hints disappear. Stage 0 can suppress weak signals on mixed turns, and the gate leaves `none` turns untouched.
- **Always on** predicts all app, account and skill labels in one pass and uses the same card renderer. It can abstain. This arm uses the classifier alone, with neither Stage 0 nor fallback hints.

An account prediction implies its app. Both accounts may be correct on an explicit multi-account request. A genuinely unresolved account requires no account label. Dependency cards and hints do not count as independent predictions. The trivial comparator is the most frequent complete label set in training, with ties settled lexically.

For each model and arm, choose a single acceptance threshold from log-odds cutoffs `-2, -1, 0, 1, 2, 3`, using complete label-set accuracy on `calibration.jsonl`. For the gated arm, try both gate choices. Break a tie by fewer invocations, then by the higher acceptance cutoff, then by the stricter gate. Treat the scores as classification scores. This procedure does not estimate reliable deployment probabilities.

## Held-out evaluation

Hand-author the fixture splits before scoring. Put variants of a scenario in the same group and split. Freeze all three files and their digests before the first held-out run. `test.jsonl` is scored once per frozen design. Reruns replicate it and may refresh timing, but the held-out results cannot drive changes to labels, features, or selection settings. The author designed all three splits, so this is a held-out split for model fitting and policy selection, with no claim of blinding or a representative estimate of live traffic.

The primary endpoint is exact label-set accuracy. Report app/account-only exact-set accuracy alongside it so adding the skill does not obscure app routing. Report micro precision and recall for apps, accounts and skills, missing account labels, turns with wrong account cards, full-card, hint-only, and total context injection on unrelated turns, and missing gold routes covered by a hint. Count baseline misses ineligible for the selected gate, distinguishing missing candidates from skipped calls. On calibration, compute the maximum number of exact-set corrections allowed by each gate even with perfect predictions. Show the paired difference from Stage 0 and the paired history effect for each model arm with 95% percentile intervals from 2,000 bootstrap resamples of whole test groups, using seed `12026`. These intervals describe variability across the fixture groups. Report the results for turns with and without a previous turn, including stale context cases.

A Stage 1 follow-up for this candidate needs at least a 10 percentage-point gain in exact-set accuracy over Stage 0 with a paired lower bound above zero, fewer missed account labels, no increase in turns with a wrong account card or an unrelated turn receiving a full card, and no more than 1 ms added warm p95 wall time. Evaluate both history variants and both policies descriptively. The gate is the deployment candidate, and latest prompt + `cwd` is the prespecified decision arm. The other arms cannot rescue it after inspection. Even a pass only warrants further validation. A small synthetic holdout may leave the decision uncertain. Keep the intervals and limitations with the measured result.

## Latency and cost

Warm each policy once on the test set, then time 25 interleaved repetitions, with policy order shuffled independently of results. Measure selection, applicable model feature extraction and inference, and rendering in one process. Include dependency expansion in rendering. Exclude process startup, manifest I/O, model fit and hook state or logging. Report p50 and p95, and identify the execution environment. Treat local latencies as measurements for this path.

Measure UTF-8 bytes for the actual main-model injection and for an illustrative remote classifier request and label response. Estimate tokens separately as `ceil(bytes / 4)` per string. The remote envelope consists of target descriptions, the textual inputs and a label response, with no provider framing. Report it per turn and per invocation. Apply a symbolic input price formula to the static main prefix, turn-tail injection and remote input, and show example cache assumptions. The local candidate has zero billed System 1 tokens. No provider tokenizer, cache hit rate, price, or hook end-to-end latency is observed here.

## Evidence boundaries

The checked-in router log schema exposes decisions, but has no gold intent or score labels. Live calibration needs approved aggregate evidence that can evaluate those decisions. The harness uses repository fixtures only. Cross-provider trigger-description reliability and whether Codex notices a trust reminder require provider-side evidence. They remain outside this experiment.

## Replay on the native skill path

PR #38 added deterministic skill routing while this evaluation was in progress. The original app-only replay had already scored the holdout. This replay uses the now-shipped skill loader and renderer with a synthetic exact trigger equal to the opted-in skill name. It keeps the original prompt files and checksums, threshold grids, and decision rule. The repository paths are lexical fixture values so local filesystem aliases cannot change the route. The unrelated safety guardrail counts full-card injections. Report hint-only injections and total unrelated injections alongside it.
