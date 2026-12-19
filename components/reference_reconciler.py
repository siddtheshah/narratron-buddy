"""Decision-provider-backed reference name reconciliation for characters and scenes."""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from providers import (
    ChoiceQuestion,
    DecisionProvider,
    DecisionQuestion,
    DecisionRequest,
    PredicateQuestion,
)
from providers.decision_provider import MAX_CHOICE_OPTIONS

logger = logging.getLogger(__name__)

ReferenceKind = Literal["character", "scene"]

REFERENCE_RECONCILIATION_THRESHOLD: float = 0.75
_DEFAULT_NONE_CHOICE: str = "none"
_FALLBACK_NONE_CHOICE: str = "__new_reference__"


def slug_key(name: str) -> str:
    """Normalize a reference name into a canonical alphanumeric underscore slug."""
    return re.sub(r"[^a-zA-Z0-9]+", "_", name.strip().lower()).strip("_")


@dataclass(frozen=True)
class ReferenceCandidate:
    """An existing canonical reference eligible as a reconciliation target."""

    name: str
    kind: ReferenceKind
    description: str = ""

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("ReferenceCandidate name cannot be empty.")


@dataclass(frozen=True)
class ReconciliationResult:
    """Outcome of reconciling a requested reference name against existing references."""

    requested_name: str
    resolved_name: str
    reconciled: bool
    matched_kind: ReferenceKind | None = None


class ReferenceReconciler:
    """Reconcile incoming reference names against existing canonical references."""

    def __init__(
        self,
        decision_provider: DecisionProvider,
        *,
        threshold: float = REFERENCE_RECONCILIATION_THRESHOLD,
    ) -> None:
        if decision_provider is None:
            raise ValueError("decision_provider is required.")
        if threshold < 0.0 or threshold > 1.0:
            raise ValueError("threshold must be between 0.0 and 1.0.")
        self._decision_provider = decision_provider
        self._threshold = threshold

    @property
    def decision_provider(self) -> DecisionProvider:
        return self._decision_provider

    @property
    def threshold(self) -> float:
        return self._threshold

    def reconcile(
        self,
        requested_name: str,
        candidates: Sequence[ReferenceCandidate],
        *,
        kind: ReferenceKind | None = None,
        context: str = "",
    ) -> ReconciliationResult:
        """Reconcile a single reference name against existing candidates."""
        clean_name = requested_name.strip()
        if not clean_name:
            return ReconciliationResult(
                requested_name=requested_name,
                resolved_name="",
                reconciled=False,
                matched_kind=None,
            )
        results = self.reconcile_many(
            (clean_name,),
            candidates,
            kind=kind,
            context=context,
        )
        return results[clean_name]

    def reconcile_many(
        self,
        requested_names: Sequence[str],
        candidates: Sequence[ReferenceCandidate],
        *,
        kind: ReferenceKind | None = None,
        context: str = "",
    ) -> dict[str, ReconciliationResult]:
        """Reconcile multiple reference names in a single DecisionProvider call."""
        cleaned_names: list[str] = []
        seen_requested: set[str] = set()
        for raw_name in requested_names:
            clean = raw_name.strip()
            if clean and clean not in seen_requested:
                seen_requested.add(clean)
                cleaned_names.append(clean)

        if not cleaned_names:
            return {}

        deduped_candidates = self._dedupe_candidates(candidates, kind=kind)
        if not deduped_candidates:
            return {
                name: ReconciliationResult(
                    requested_name=name,
                    resolved_name=name,
                    reconciled=False,
                    matched_kind=None,
                )
                for name in cleaned_names
            }

        by_slug: dict[str, ReferenceCandidate] = {
            slug_key(candidate.name): candidate for candidate in deduped_candidates
        }
        results: dict[str, ReconciliationResult] = {}
        unmatched: list[str] = []

        for name in cleaned_names:
            exact = by_slug.get(slug_key(name))
            if exact is not None:
                results[name] = ReconciliationResult(
                    requested_name=name,
                    resolved_name=exact.name,
                    reconciled=False,
                    matched_kind=exact.kind,
                )
            else:
                unmatched.append(name)

        if not unmatched:
            return results

        candidate_by_name: dict[str, ReferenceCandidate] = {
            candidate.name: candidate for candidate in deduped_candidates
        }
        candidate_names = tuple(candidate_by_name.keys())
        none_choice = (
            _DEFAULT_NONE_CHOICE
            if _DEFAULT_NONE_CHOICE not in candidate_by_name
            else _FALLBACK_NONE_CHOICE
        )
        choices = candidate_names + (none_choice,)

        kind_label = f"{kind} " if kind is not None else ""
        questions: list[DecisionQuestion] = []
        question_keys: list[tuple[str, str, str]] = []
        single_item = len(unmatched) == 1

        for index, name in enumerate(unmatched):
            choice_q_name = "matched_reference" if single_item else f"matched_reference_{index}"
            pred_q_name = "is_same_reference" if single_item else f"is_same_reference_{index}"
            question_keys.append((name, choice_q_name, pred_q_name))
            questions.append(
                ChoiceQuestion(
                    name=choice_q_name,
                    instructions=(
                        f"Select the single existing canonical {kind_label}reference that '{name}' "
                        f"refers to, or '{none_choice}' if '{name}' is a distinct new reference. "
                        "Match ONLY when the name clearly refers to the same entity or location "
                        "(such as nicknames, shortened names, added/dropped titles or leading articles, "
                        "minor spelling/punctuation variations, or unambiguous aliases). "
                        f"Choose '{none_choice}' for distinct characters, different rooms/sub-locations, "
                        "or uncertain matches."
                    ),
                    choices=choices,
                )
            )
            questions.append(
                PredicateQuestion(
                    name=pred_q_name,
                    instructions=(
                        f"Does '{name}' clearly refer to the exact same existing {kind_label}entity or "
                        "location as the selected candidate? Return true ONLY for clear same-entity "
                        "matches (nicknames, titles, articles, spelling variants, unambiguous aliases); "
                        "return false for distinct entities, separate sub-locations, or uncertain matches."
                    ),
                )
            )

        candidate_lines = [
            f"- {candidate.name} ({candidate.kind})"
            + (f": {candidate.description.strip()}" if candidate.description.strip() else "")
            for candidate in deduped_candidates
        ]
        input_sections = [
            "Requested Reference Name(s):\n" + "\n".join(f"- {name}" for name in unmatched),
            "Existing Canonical References:\n" + "\n".join(candidate_lines),
        ]
        clean_context = context.strip()
        if clean_context:
            input_sections.append(f"Context:\n{clean_context}")

        decision = self._decision_provider.decide(
            DecisionRequest(
                input_text="\n\n".join(input_sections),
                questions=tuple(questions),
            )
        )

        for name, choice_q_name, pred_q_name in question_keys:
            choice_answer = decision.get_choice(choice_q_name)
            predicate_answer = decision.get_predicate(pred_q_name)
            matched = candidate_by_name.get(choice_answer.choice)
            if (
                choice_answer.choice == none_choice
                or matched is None
                or not predicate_answer.passed(self._threshold)
            ):
                results[name] = ReconciliationResult(
                    requested_name=name,
                    resolved_name=name,
                    reconciled=False,
                    matched_kind=None,
                )
            else:
                logger.debug(
                    "[ReferenceReconciler] Reconciled '%s' -> '%s' (%s, prob=%.3f, threshold=%.2f)",
                    name,
                    matched.name,
                    matched.kind,
                    predicate_answer.probability,
                    self._threshold,
                )
                results[name] = ReconciliationResult(
                    requested_name=name,
                    resolved_name=matched.name,
                    reconciled=True,
                    matched_kind=matched.kind,
                )

        return results

    @staticmethod
    def _dedupe_candidates(
        candidates: Sequence[ReferenceCandidate],
        *,
        kind: ReferenceKind | None,
    ) -> list[ReferenceCandidate]:
        max_candidates = MAX_CHOICE_OPTIONS - 1
        deduped: list[ReferenceCandidate] = []
        seen_names: set[str] = set()
        seen_slugs: set[str] = set()
        for candidate in candidates:
            if kind is not None and candidate.kind != kind:
                continue
            clean_name = candidate.name.strip()
            slug = slug_key(clean_name)
            if not clean_name or not slug or clean_name in seen_names or slug in seen_slugs:
                continue
            seen_names.add(clean_name)
            seen_slugs.add(slug)
            deduped.append(
                ReferenceCandidate(
                    name=clean_name,
                    kind=candidate.kind,
                    description=candidate.description,
                )
            )
            if len(deduped) >= max_candidates:
                break
        return deduped


__all__ = [
    "REFERENCE_RECONCILIATION_THRESHOLD",
    "ReconciliationResult",
    "ReferenceCandidate",
    "ReferenceKind",
    "ReferenceReconciler",
    "slug_key",
]
