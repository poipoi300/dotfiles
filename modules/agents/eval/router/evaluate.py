"""Run the System 1 routing experiment on the repository's synthetic fixtures."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, replace
import json
from math import ceil, log
from pathlib import Path
import platform
from random import Random
import re
import sys
from time import perf_counter_ns

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures"
CASE_ROOT = Path("/routing-fixture")
sys.path.insert(0, str(HERE.parents[1] / "home" / ".agents" / "hooks"))

from app_router import (  # noqa: E402
    AppManifest, RouteDecision, normalize_text, render_playbooks,
    select_candidates, validate_all,
)

SKILL = "skill:proofread"
CATALOG = {
    "daybook": "Synthetic calendar and availability.",
    "postbox": "Synthetic mail with separate Orchard and Quarry workspaces.",
    "postbox/orchard": "Orchard desk",
    "postbox/quarry": "Quarry desk",
    SKILL: "Proofread the supplied prose for spelling, grammar, and punctuation.",
}
CUTOFFS = (-2, -1, 0, 1, 2, 3)
GATES = (1, 2)  # Weak or unresolved exact, and unresolved exact only.
SEED = 12026
REPETITIONS = 25


@dataclass(frozen=True)
class Case:
    group: str
    prompt: str
    cwd: Path
    previous: str = ""
    gold: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Policy:
    arm: str = "deterministic"
    gate: int = 0
    cutoff: int = 0


@dataclass(frozen=True)
class RoutingResult:
    labels: frozenset[str]
    hints: frozenset[str]
    tail: str
    prediction: frozenset[str] | None


@dataclass(frozen=True)
class Observation:
    labels: frozenset[str]
    hints: frozenset[str]
    tail_bytes: int
    remote_input_bytes: int = 0
    remote_output_bytes: int = 0


def complete_labels(labels: Iterable[str]) -> frozenset[str]:
    values = frozenset(labels)
    return values | {label.split("/", 1)[0] for label in values if "/" in label}


def load_catalog() -> dict[str, AppManifest]:
    manifests = validate_all(FIXTURES / "apps", skills_root=FIXTURES / "skills")
    postbox = manifests["postbox"]
    # The fixture cwd and repository triggers share a lexical namespace.
    accounts = {
        name: replace(account, triggers=replace(account.triggers, repos=(CASE_ROOT / name,)))
        for name, account in postbox.accounts.items()
    }
    return {**manifests, postbox.id: replace(postbox, accounts=accounts)}


def load_cases(split: str) -> list[Case]:
    cases = []
    for line in (FIXTURES / f"{split}.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        gold = frozenset(row["gold"])
        if not gold <= CATALOG.keys() or gold != complete_labels(gold):
            raise ValueError(f"Invalid labels in {split}/{row['group']}")
        cases.append(Case(row["group"], row["prompt"], Path(row.get("cwd", CASE_ROOT)),
                          row.get("previous", ""), gold))
    return cases


def validate_splits(splits: dict[str, list[Case]]) -> None:
    for key, get_value in (
        ("group", lambda case: case.group),
        ("prompt", lambda case: " ".join(re.findall(r"\w+", normalize_text(case.prompt)))),
    ):
        owners: dict[str, str] = {}
        for split, cases in splits.items():
            for case in cases:
                value = get_value(case)
                if owners.setdefault(value, split) != split:
                    raise ValueError(f"Shared {key} across fixture splits: {value!r}")


def features(case: Case, history: bool) -> list[str]:
    fields = [("prompt", case.prompt), ("cwd", case.cwd.as_posix())]
    if history:
        fields.append(("previous", case.previous))
    return sorted({f"{field}:{token}" for field, value in fields
                   for token in re.findall(r"\w+", normalize_text(value))})


class Classifier:
    """One-vs-rest Bernoulli naive Bayes over the fixed routing label catalog."""

    def __init__(self, train: list[Case], *, history: bool):
        self.history = history
        rows = [(features(case, history), case.gold) for case in train]
        totals = Counter(feature for words, _ in rows for feature in words)
        self.weights: dict[str, tuple[float, dict[str, float]]] = {}
        for label in CATALOG:
            positives = [words for words, gold in rows if label in gold]
            counts = Counter(feature for words in positives for feature in words)
            n_pos, n_neg = len(positives), len(rows) - len(positives)
            bias = log((n_pos + 1) / (n_neg + 1))
            weights = {}
            for feature, total in totals.items():
                p = (counts[feature] + 1) / (n_pos + 2)
                q = (total - counts[feature] + 1) / (n_neg + 2)
                absent = log((1 - p) / (1 - q))
                bias += absent
                weights[feature] = log(p / q) - absent
            self.weights[label] = bias, weights

    def scores(self, case: Case) -> dict[str, float]:
        words = features(case, self.history)
        return {label: bias + sum(weights.get(word, 0.0) for word in words)
                for label, (bias, weights) in self.weights.items()}

    def predict(self, case: Case, cutoff: int) -> frozenset[str]:
        return complete_labels(label for label, score in self.scores(case).items() if score >= cutoff)


def target_label(manifests: dict[str, AppManifest], target_id: str) -> str:
    app = target_id.split("/", 1)[0]
    return f"skill:{target_id}" if manifests[app].is_skill else target_id


def decision_labels(manifests: dict[str, AppManifest], decision: RouteDecision) -> frozenset[str]:
    return complete_labels(target_label(manifests, f"{app}/{account}" if account else app)
                           for app, account in decision.full_targets)


def routing_opportunity(manifests: dict[str, AppManifest], decision: RouteDecision,
                        gate: int) -> frozenset[str]:
    evidence = {"exact": 2, "weak": 1, "none": 0}[decision.tier]
    if not decision.hint_targets or evidence < gate:
        return frozenset()
    hints = {target_label(manifests, hint.target_id) for hint in decision.hint_targets}
    if decision.tier == "weak":
        hints |= {label for label in CATALOG if "/" in label and label.split("/", 1)[0] in hints}
    return complete_labels(hints | {SKILL})


def addition_targets(labels: frozenset[str]) -> list[tuple[str, str | None]]:
    accounts = [label.split("/", 1) for label in sorted(labels) if "/" in label]
    generic = {label for label in labels if "/" not in label} - {app for app, _ in accounts}
    return [(label.removeprefix("skill:"), None) for label in sorted(generic)] + [
        (app, account) for app, account in accounts
    ]


def route(manifests: dict[str, AppManifest], case: Case, policy: Policy,
          model: Classifier | None = None) -> RoutingResult:
    decision = (RouteDecision("none", (), (), ()) if policy.arm == "always"
                else select_candidates(manifests, case.prompt, case.cwd))
    labels = decision_labels(manifests, decision)
    eligible = routing_opportunity(manifests, decision, policy.gate) if policy.arm == "gated" else CATALOG.keys()
    prediction = model.predict(case, policy.cutoff) if model is not None and eligible else None
    routed = labels if prediction is None else labels | (prediction & eligible)
    targets = decision.full_targets if routed == labels else addition_targets(routed)
    pasted = {f"{app}/{account}" if account else app for app, account in targets}
    hints = [hint for hint in decision.hint_targets if hint.target_id not in pasted]
    # The experiment measured pasted playbooks, so this still does, although the hook now sends only hints.
    # `render_playbooks` lists the accounts of a matched app itself.
    lines = [f"- {hint.target_id}: {hint.description}" for hint in hints if decision.tier == "weak"]
    tail = "\n".join([render_playbooks(manifests, targets), *lines])
    return RoutingResult(routed, frozenset(target_label(manifests, hint.target_id) for hint in hints), tail, prediction)


def measure_bytes(value: str) -> int:
    return len(value.encode("utf-8"))


def observe(manifests: dict[str, AppManifest], case: Case, policy: Policy,
            model: Classifier | None = None) -> Observation:
    result = route(manifests, case, policy, model)
    tail_bytes = measure_bytes(result.tail)
    if result.prediction is None:
        return Observation(result.labels, result.hints, tail_bytes)
    request = {"labels": CATALOG, "prompt": case.prompt, "cwd": case.cwd.as_posix()}
    if model.history:
        request["previous"] = case.previous
    return Observation(result.labels, result.hints, tail_bytes,
                       json_bytes(request), json_bytes(sorted(result.prediction)))


def json_bytes(value: object) -> int:
    return measure_bytes(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def fit_policy(manifests: dict[str, AppManifest], calibration: list[Case],
               model: Classifier, arm: str) -> Policy:
    choices = [Policy(arm, gate, cutoff)
               for gate in (GATES if arm == "gated" else (0,)) for cutoff in CUTOFFS]

    def key(policy: Policy) -> tuple[int, int, int, int]:
        results = [route(manifests, case, policy, model) for case in calibration]
        correct = sum(result.labels == case.gold for case, result in zip(calibration, results, strict=True))
        calls = sum(result.prediction is not None for result in results)
        return correct, -calls, policy.cutoff, policy.gate

    return max(choices, key=key)


def ratio(count: int, total: int) -> float | None:
    return count / total if total else None


def metrics(cases: list[Case], results: list[Observation]) -> dict:
    pairs = list(zip(cases, results, strict=True))
    exact = sum(case.gold == result.labels for case, result in pairs)
    app_account_exact = sum(case.gold - {SKILL} == result.labels - {SKILL} for case, result in pairs)
    kinds = {
        "app": {label for label in CATALOG if "/" not in label and label != SKILL},
        "account": {label for label in CATALOG if "/" in label},
        "skill": {SKILL},
    }
    by_kind = {}
    for kind, labels in kinds.items():
        expected = sum(len(case.gold & labels) for case in cases)
        predicted = sum(len(result.labels & labels) for result in results)
        hits = sum(len(case.gold & result.labels & labels) for case, result in pairs)
        by_kind[kind] = {"precision": ratio(hits, predicted), "recall": ratio(hits, expected),
                         "hits": hits, "predicted": predicted, "expected": expected, "missed": expected - hits}
    wrong_account = [(case, result) for case, result in pairs if (result.labels - case.gold) & kinds["account"]]
    unrelated = [(case, result) for case, result in pairs if not case.gold]
    return {
        "exact": exact, "accuracy": ratio(exact, len(cases)), "app_account_exact": app_account_exact,
        "kinds": by_kind,
        "wrong_account_turns": len(wrong_account),
        "wrong_account_groups": len({case.group for case, _ in wrong_account}),
        "unrelated_full_card_turns": sum(bool(result.labels) for _, result in unrelated),
        "unrelated_hint_only_turns": sum(bool(result.hints) and not result.labels for _, result in unrelated),
        "unrelated_context_turns": sum(bool(result.tail_bytes) for _, result in unrelated),
        "unrelated_turns": len(unrelated), "unrelated_groups": len({case.group for case, _ in unrelated}),
        "hinted_gold_misses": sum(len((case.gold - result.labels) & result.hints) for case, result in pairs),
    }


def gate_limits(manifests: dict[str, AppManifest], cases: list[Case], gate: int) -> dict:
    counts = {"oracle_exact_corrections": 0, "calls": 0,
              "misses_on_skipped_turns": 0, "misses_outside_candidates": 0}
    for case in cases:
        decision = select_candidates(manifests, case.prompt, case.cwd)
        eligible = routing_opportunity(manifests, decision, gate)
        existing = decision_labels(manifests, decision)
        missing = case.gold - existing
        counts["calls"] += bool(eligible)
        if eligible:
            counts["misses_outside_candidates"] += len(missing - eligible)
        else:
            counts["misses_on_skipped_turns"] += len(missing)
        counts["oracle_exact_corrections"] += bool(missing) and existing <= case.gold and missing <= eligible
    return counts


def percentile(values: list[int | float], part: float) -> int | float:
    return sorted(values)[max(0, ceil(part * len(values)) - 1)]


def bootstrap_delta(groups: list[str], before: list[int], after: list[int]) -> list[float]:
    changes: dict[str, list[int]] = defaultdict(list)
    for group, old, new in zip(groups, before, after, strict=True):
        changes[group].append(new - old)
    blocks = [(sum(values), len(values)) for _, values in sorted(changes.items())]
    rng = Random(SEED)
    deltas = []
    for _ in range(2000):
        draw = rng.choices(blocks, k=len(blocks))
        deltas.append(sum(change for change, _ in draw) / sum(size for _, size in draw))
    return [percentile(deltas, 0.025), percentile(deltas, 0.975)]


def cost_totals(results: list[Observation]) -> dict:
    totals = {"calls": sum(bool(result.remote_input_bytes) for result in results)}
    for field in ("tail_bytes", "remote_input_bytes", "remote_output_bytes"):
        sizes = [getattr(result, field) for result in results]
        totals[field] = sum(sizes)
        totals[field.replace("_bytes", "_token_proxy")] = sum(ceil(size / 4) for size in sizes)
    return totals


def latency(manifests: dict[str, AppManifest], cases: list[Case],
            arms: dict[str, tuple[Policy, Classifier | None]]) -> dict:
    slots = list(arms)
    samples = {name: [] for name in slots}
    rng = Random(SEED)
    for repeat in range(REPETITIONS + 1):
        batches = {name: [] for name in slots}
        for case in cases:
            rng.shuffle(slots)
            for name in slots:
                start = perf_counter_ns()
                route(manifests, case, *arms[name])
                elapsed = perf_counter_ns() - start
                batches[name].append(elapsed)
        if repeat:
            for name, elapsed_samples in batches.items():
                samples[name].append(elapsed_samples)
    output = {}
    for name, batches in samples.items():
        flattened = [elapsed / 1000 for batch in batches for elapsed in batch]
        p95s = [percentile(batch, 0.95) / 1000 for batch in batches]
        output[name] = {"p50_us": percentile(flattened, 0.5), "p95_us": percentile(flattened, 0.95),
                        "repeat_p95_range_us": [min(p95s), max(p95s)], "samples": len(flattened)}
    return output


def main() -> None:
    manifests = load_catalog()
    train, calibration = (load_cases(split) for split in ("train", "calibration"))
    arms = {"deterministic": (Policy(), None)}
    for key, history in (("latest", False), ("recent", True)):
        model = Classifier(train, history=history)
        for arm in ("gated", "always"):
            arms[f"{arm}_{key}"] = fit_policy(manifests, calibration, model, arm), model

    # No policy choice below this point.
    test = load_cases("test")
    splits = {"train": train, "calibration": calibration, "test": test}
    validate_splits(splits)
    groups = [case.group for case in test]
    outcomes = {key: [observe(manifests, case, *arm) for case in test]
                for key, arm in arms.items()}
    by_accuracy = {key: [int(case.gold == result.labels) for case, result in zip(test, rows, strict=True)]
                   for key, rows in outcomes.items()}
    majority = min(Counter(case.gold for case in train).items(),
                   key=lambda entry: (-entry[1], sorted(entry[0])))[0]
    summary = {
        "python": platform.python_version(), "repetitions": REPETITIONS,
        "splits": {key: {"cases": len(cases), "groups": len({case.group for case in cases})}
                   for key, cases in splits.items()},
        "majority": {"labels": sorted(majority), "exact": sum(case.gold == majority for case in test)},
        "calibration_gate_limits": {gate: gate_limits(manifests, calibration, gate) for gate in GATES},
        "accuracy": {key: metrics(test, rows) for key, rows in outcomes.items()},
        "policy": {key: vars(policy) for key, (policy, _) in arms.items()},
        "gated_test_limits": {key: gate_limits(manifests, test, policy.gate)
                              for key, (policy, _) in arms.items() if policy.arm == "gated"},
        "latency": latency(manifests, test, arms),
        "cost": {key: cost_totals(rows) for key, rows in outcomes.items()},
        "accuracy_delta_ci95": {key: bootstrap_delta(groups, by_accuracy["deterministic"], values)
                                for key, values in by_accuracy.items() if key != "deterministic"},
        "history": {},
    }
    for arm in ("gated", "always"):
        latest, recent = (by_accuracy[f"{arm}_{context}"] for context in ("latest", "recent"))
        summary["history"][arm] = {
            "delta_ci95": bootstrap_delta(groups, latest, recent),
            "slices": {},
        }
        for name, include in (
            ("previous", lambda case: bool(case.previous)),
            ("no_previous", lambda case: not case.previous),
            ("stale", lambda case: case.group == "irrelevant-history"),
        ):
            delta = [new - old for case, old, new in zip(test, latest, recent, strict=True) if include(case)]
            summary["history"][arm]["slices"][name] = {
                "turns": len(delta), "corrected": delta.count(1), "regressed": delta.count(-1),
            }
    print(json.dumps(summary, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
