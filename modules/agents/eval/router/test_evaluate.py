"""Tests for the offline System 1 comparison."""

from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import patch

from evaluate import (
    CASE_ROOT, SKILL, Case, Classifier, Observation, Policy, bootstrap_delta,
    complete_labels, fit_policy, load_cases, load_catalog, metrics, observe, route,
    routing_opportunity, validate_splits,
)
from app_router import select_candidates


POSTBOX = "postbox"
ORCHARD = "postbox/orchard"
QUARRY = "postbox/quarry"


class EvaluationTests(unittest.TestCase):
    def setUp(self):
        self.manifests = load_catalog()

    def test_fixture_groups_and_latest_prompts_stay_in_one_split(self):
        splits = {name: load_cases(name) for name in ("train", "calibration", "test")}
        validate_splits(splits)
        with self.assertRaisesRegex(ValueError, "group"):
            validate_splits({"train": splits["train"], "test": splits["train"]})
        copied = replace(splits["train"][0], group="different")
        with self.assertRaisesRegex(ValueError, "prompt"):
            validate_splits({"train": splits["train"], "test": [copied]})

    def test_exact_account_hint_is_eligible_but_mixed_weak_app_is_suppressed(self):
        case = Case("mix", "Open Postbox and check the calendar", Path("/routing-fixture"))
        decision = select_candidates(self.manifests, case.prompt, case.cwd)
        self.assertEqual(decision.tier, "exact")
        self.assertEqual(routing_opportunity(self.manifests, decision, 2), {POSTBOX, ORCHARD, QUARRY, SKILL})

    def test_deterministic_routes_an_opted_in_skill(self):
        case = Case("skill", "Proofread the draft", CASE_ROOT)
        result = route(self.manifests, case, Policy())
        self.assertEqual(result.labels, {SKILL})
        self.assertIn("## Skill `proofread`", result.tail)

    def test_virtual_repositories_do_not_resolve_against_the_host(self):
        resolve = Path.resolve

        def resolve_path(path, *args, **kwargs):
            if path.is_relative_to(CASE_ROOT):
                raise AssertionError("The lexical fixture paths should never be resolved")
            return resolve(path, *args, **kwargs)

        with patch.object(Path, "resolve", resolve_path):
            manifests = load_catalog()
            case = Case("repo", "Find the queued record", CASE_ROOT / "orchard" / "notes")
            self.assertEqual(route(manifests, case, Policy()).labels, {POSTBOX, ORCHARD})

    def test_account_request_restores_both_and_keeps_hints_on_abstention(self):
        case = Case("tie", "Read Orchard desk and Quarry desk", Path("/routing-fixture"))
        baseline = observe(self.manifests, case, Policy())
        self.assertEqual(baseline.labels, {POSTBOX})
        self.assertEqual(baseline.hints, {ORCHARD, QUARRY})
        self.assertGreater(baseline.tail_bytes, 0)

        class Predict:
            history = False

            def __init__(self, *labels):
                self.labels = frozenset(labels)

            def predict(self, case, cutoff):
                return self.labels

        resolved = observe(self.manifests, case, Policy("gated", 2, 0), Predict(ORCHARD, QUARRY, "daybook"))
        self.assertEqual(resolved.labels, {POSTBOX, ORCHARD, QUARRY})
        self.assertEqual(resolved.hints, set())
        abstained = observe(self.manifests, case, Policy("gated", 2, 0), Predict())
        self.assertEqual(abstained.hints, baseline.hints)
        self.assertEqual(abstained.tail_bytes, baseline.tail_bytes)
        self.assertGreater(abstained.remote_input_bytes, 0)

    def test_no_call_on_none_and_an_exact_account_cannot_be_changed(self):
        class NeverCalled:
            def predict(self, case, cutoff):
                raise AssertionError("The gated policy should skip this case")

        for prompt, gold in [("Patch the lexer", set()), ("Read Orchard desk", {POSTBOX, ORCHARD})]:
            case = Case("skip", prompt, Path("/routing-fixture"))
            result = observe(self.manifests, case, Policy("gated", 1, 0), NeverCalled())
            self.assertEqual(result.labels, gold)
            self.assertEqual(result.remote_input_bytes, 0)

    def test_hints_and_dependency_cards_are_not_account_hits(self):
        case = Case("score", "Find the report", Path("/routing-fixture"), gold=complete_labels({ORCHARD}))
        result = Observation(frozenset({POSTBOX, QUARRY}), frozenset({ORCHARD}), 100)
        stats = metrics([case], [result])
        self.assertEqual(stats["accuracy"], 0)
        self.assertEqual(stats["kinds"]["account"]["missed"], 1)
        self.assertEqual(stats["hinted_gold_misses"], 1)
        self.assertEqual(stats["wrong_account_turns"], 1)
        unrelated = metrics([replace(case, gold=frozenset())] * 2, [
            result, Observation(frozenset(), frozenset({ORCHARD}), 80),
        ])
        self.assertEqual(unrelated["unrelated_full_card_turns"], 1)
        self.assertEqual(unrelated["unrelated_hint_only_turns"], 1)
        self.assertEqual(unrelated["unrelated_context_turns"], 2)
        baseline = observe(self.manifests, replace(case, prompt="Read Orchard desk"), Policy())
        self.assertEqual(baseline.labels, {POSTBOX, ORCHARD})

    def test_group_bootstrap_is_paired(self):
        groups = ["one", "one", "two", "two"]
        self.assertEqual(bootstrap_delta(groups, [0, 1, 0, 1], [0, 1, 0, 1]), [0, 0])
        self.assertEqual(bootstrap_delta(groups, [0, 0, 0, 0], [1, 1, 1, 1]), [1, 1])

    def test_classifier_learns_and_history_can_change_predictions(self):
        cases = load_cases("train")
        base = Classifier(cases, history=False)
        recent = Classifier(cases, history=True)
        case = Case("probe", "Bring the report back to the inbox", Path("/routing-fixture"),
                    previous="Quarry desk dispatch from the Quarry workspace")
        self.assertEqual(base.scores(case), base.scores(replace(case, previous="")))
        self.assertGreater(recent.scores(case)[QUARRY], recent.scores(replace(case, previous=""))[QUARRY])

    def test_calibration_ties_prefer_fewer_calls_then_higher_cutoff(self):
        case = Case("weak", "Read my mail", Path("/routing-fixture"))
        trained = Classifier(load_cases("train"), history=False)
        self.assertEqual(fit_policy(self.manifests, [case], trained, "gated"), Policy("gated", 2, 3))


if __name__ == "__main__":
    unittest.main()
