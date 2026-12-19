"""Unit tests for ReferenceReconciler."""

from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from components.reference_reconciler import (
    ReferenceCandidate,
    ReferenceReconciler,
)
from providers import (
    ChoiceAnswer,
    DecisionProvider,
    DecisionProviderError,
    DecisionRequest,
    DecisionResult,
    PredicateAnswer,
)


class TestReferenceReconciler(unittest.TestCase):
    def setUp(self) -> None:
        self.decision_provider = MagicMock(spec=DecisionProvider)
        self.reconciler = ReferenceReconciler(decision_provider=self.decision_provider)

    def test_init_validates_arguments(self) -> None:
        with self.assertRaises(ValueError):
            ReferenceReconciler(decision_provider=None)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ReferenceReconciler(decision_provider=self.decision_provider, threshold=1.5)
        with self.assertRaises(ValueError):
            ReferenceReconciler(decision_provider=self.decision_provider, threshold=-0.1)

    def test_empty_name_or_candidates_skips_decision_provider(self) -> None:
        empty_res = self.reconciler.reconcile("   ", [ReferenceCandidate("Captain Vane", "character")])
        self.assertEqual(empty_res.resolved_name, "")
        self.assertFalse(empty_res.reconciled)

        no_cand_res = self.reconciler.reconcile("Captain Vane", [])
        self.assertEqual(no_cand_res.resolved_name, "Captain Vane")
        self.assertFalse(no_cand_res.reconciled)
        self.decision_provider.decide.assert_not_called()

    def test_exact_or_slug_match_fast_paths_without_decision_provider(self) -> None:
        candidates = [
            ReferenceCandidate(name="Captain Vane", kind="character", description="Scarred pirate captain"),
            ReferenceCandidate(name="Crystal Cavern", kind="scene", description="Glowing cave"),
        ]
        res = self.reconciler.reconcile("captain_vane", candidates, kind="character")
        self.assertEqual(res.resolved_name, "Captain Vane")
        self.assertFalse(res.reconciled)
        self.assertEqual(res.matched_kind, "character")
        self.decision_provider.decide.assert_not_called()

    def test_reconciles_close_name_when_choice_and_predicate_pass(self) -> None:
        candidates = [
            ReferenceCandidate(name="Captain Vane", kind="character", description="Scarred pirate captain"),
            ReferenceCandidate(name="Mira", kind="character", description="Quartermaster"),
        ]
        self.decision_provider.decide.return_value = DecisionResult(
            provider="test",
            model="test",
            answers={
                "matched_reference": ChoiceAnswer(name="matched_reference", choice="Captain Vane"),
                "is_same_reference": PredicateAnswer(name="is_same_reference", probability=0.92),
            },
        )

        res = self.reconciler.reconcile(
            "Capt. Vane",
            candidates,
            kind="character",
            context="The scarred captain adjusts his tricorn hat.",
        )

        self.assertTrue(res.reconciled)
        self.assertEqual(res.requested_name, "Capt. Vane")
        self.assertEqual(res.resolved_name, "Captain Vane")
        self.assertEqual(res.matched_kind, "character")
        self.decision_provider.decide.assert_called_once()
        req: DecisionRequest = self.decision_provider.decide.call_args.args[0]
        self.assertIn("Capt. Vane", req.input_text)
        self.assertIn("Captain Vane", req.input_text)
        self.assertIn("tricorn hat", req.input_text)

    def test_rejects_reconciliation_when_predicate_below_threshold(self) -> None:
        candidates = [
            ReferenceCandidate(name="Crystal Cavern", kind="scene"),
        ]
        self.decision_provider.decide.return_value = DecisionResult(
            provider="test",
            model="test",
            answers={
                "matched_reference": ChoiceAnswer(name="matched_reference", choice="Crystal Cavern"),
                "is_same_reference": PredicateAnswer(name="is_same_reference", probability=0.45),
            },
        )

        res = self.reconciler.reconcile("Crystal Cavern Vault", candidates, kind="scene")

        self.assertFalse(res.reconciled)
        self.assertEqual(res.resolved_name, "Crystal Cavern Vault")
        self.assertIsNone(res.matched_kind)

    def test_rejects_reconciliation_when_none_choice_selected(self) -> None:
        candidates = [
            ReferenceCandidate(name="Mira", kind="character"),
        ]
        self.decision_provider.decide.return_value = DecisionResult(
            provider="test",
            model="test",
            answers={
                "matched_reference": ChoiceAnswer(name="matched_reference", choice="none"),
                "is_same_reference": PredicateAnswer(name="is_same_reference", probability=0.99),
            },
        )

        res = self.reconciler.reconcile("Rowan", candidates, kind="character")

        self.assertFalse(res.reconciled)
        self.assertEqual(res.resolved_name, "Rowan")
        self.assertIsNone(res.matched_kind)

    def test_reconcile_many_batches_unmatched_names_in_single_decision_call(self) -> None:
        candidates = [
            ReferenceCandidate(name="Captain Vane", kind="character"),
            ReferenceCandidate(name="Crystal Cavern", kind="scene"),
        ]
        self.decision_provider.decide.return_value = DecisionResult(
            provider="test",
            model="test",
            answers={
                "matched_reference_0": ChoiceAnswer(name="matched_reference_0", choice="Captain Vane"),
                "is_same_reference_0": PredicateAnswer(name="is_same_reference_0", probability=0.91),
                "matched_reference_1": ChoiceAnswer(name="matched_reference_1", choice="none"),
                "is_same_reference_1": PredicateAnswer(name="is_same_reference_1", probability=0.10),
            },
        )

        results = self.reconciler.reconcile_many(
            ["Crystal Cavern", "Capt. Vane", "Sunken Pier"],
            candidates,
            context="<Capt. Vane> walks from <Crystal Cavern> to <Sunken Pier>.",
        )

        self.decision_provider.decide.assert_called_once()
        self.assertFalse(results["Crystal Cavern"].reconciled)
        self.assertEqual(results["Crystal Cavern"].resolved_name, "Crystal Cavern")
        self.assertTrue(results["Capt. Vane"].reconciled)
        self.assertEqual(results["Capt. Vane"].resolved_name, "Captain Vane")
        self.assertEqual(results["Capt. Vane"].matched_kind, "character")
        self.assertFalse(results["Sunken Pier"].reconciled)
        self.assertEqual(results["Sunken Pier"].resolved_name, "Sunken Pier")

    def test_kind_filter_excludes_other_reference_kinds(self) -> None:
        candidates = [
            ReferenceCandidate(name="Harbor", kind="character"),
        ]
        res = self.reconciler.reconcile("Old Harbor", candidates, kind="scene")
        self.assertFalse(res.reconciled)
        self.assertEqual(res.resolved_name, "Old Harbor")
        self.decision_provider.decide.assert_not_called()

    def test_sentinel_fallback_when_candidate_named_none(self) -> None:
        candidates = [
            ReferenceCandidate(name="none", kind="character"),
        ]
        self.decision_provider.decide.return_value = DecisionResult(
            provider="test",
            model="test",
            answers={
                "matched_reference": ChoiceAnswer(name="matched_reference", choice="__new_reference__"),
                "is_same_reference": PredicateAnswer(name="is_same_reference", probability=0.05),
            },
        )
        res = self.reconciler.reconcile("Stranger", candidates, kind="character")
        self.assertFalse(res.reconciled)
        req: DecisionRequest = self.decision_provider.decide.call_args.args[0]
        choice_q = req.questions[0]
        self.assertIn("__new_reference__", choice_q.to_wire_dict()["choices"][-1]["value"])  # type: ignore[index]

    def test_decision_provider_errors_propagate(self) -> None:
        candidates = [ReferenceCandidate(name="Captain Vane", kind="character")]
        self.decision_provider.decide.side_effect = DecisionProviderError("backend unavailable")
        with self.assertRaises(DecisionProviderError):
            self.reconciler.reconcile("Capt. Vane", candidates, kind="character")


if __name__ == "__main__":
    unittest.main()
