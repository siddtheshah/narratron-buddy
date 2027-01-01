"""Structured planner deltas, reference updates, and private scratchpad carryover validation."""

from collections import Counter
from dataclasses import dataclass, field
import json

from pydantic import BaseModel, ConfigDict, Field

from components.notepad import NoteSnapshot, Notepad
from components.story.recorder_batch import NotePatch
from components.story.story_handoffs import CanonicalReferenceUpdate


def _reference_key(update: CanonicalReferenceUpdate) -> tuple[str, str]:
    return (update.kind, update.name.strip().casefold())


def _has_reference_changes(update: CanonicalReferenceUpdate) -> bool:
    if update.kind == "player":
        return bool(update.name.strip())
    if update.kind == "scene":
        return bool(update.description.strip())
    return bool(
        update.description.strip()
        or update.personality.strip()
        or update.motivation.strip()
        or update.quirk.strip()
        or update.gender is not None
        or update.voice_tags
    )


def merge_reference_updates(
    existing: CanonicalReferenceUpdate,
    newer: CanonicalReferenceUpdate,
) -> CanonicalReferenceUpdate:
    """Merge non-empty fields from a newer reference update onto an earlier staged one."""
    return CanonicalReferenceUpdate(
        kind=existing.kind,
        name=existing.name,
        description=newer.description or existing.description,
        personality=newer.personality or existing.personality,
        motivation=newer.motivation or existing.motivation,
        quirk=newer.quirk or existing.quirk,
        gender=newer.gender if newer.gender is not None else existing.gender,
        voice_tags=list(newer.voice_tags) if newer.voice_tags else list(existing.voice_tags),
    )


class PlannerDecision(BaseModel):
    """Single-pass planner output: note patches, optional reference updates, and private scratchpad replacement."""

    model_config = ConfigDict(extra="forbid")
    updates: list[NotePatch] = Field(default_factory=list)
    reference_updates: list[CanonicalReferenceUpdate] = Field(
        default_factory=list,
        description=(
            "Updates to player, character, or scene references. For characters, capture evolving feelings, "
            "impressions of the player, and agendas in personality/motivation/quirk, and update description "
            "when planned preparations change appearance or appearance is undefined."
        ),
    )
    scratchpad: str | None = None
    read_lore: list[str] = Field(default_factory=list)
    search_lore: list[str] = Field(default_factory=list)
    done: bool = True


@dataclass
class PlannerBatch:
    """Retain accepted planner topics and reference updates across repairs without publishing partial state."""

    notepad: Notepad
    snapshot: NoteSnapshot
    scratchpad_character_limit: int
    accepted: dict[str, str] = field(default_factory=dict)
    accepted_references: dict[tuple[str, str], CanonicalReferenceUpdate] = field(default_factory=dict)
    rejected: dict[str, str] = field(default_factory=dict)
    scratchpad: str | None = None
    scratchpad_accepted: bool = False

    def validate(self, decision: PlannerDecision) -> dict[str, str]:
        """Validate one attempt's patches, reference updates, and optional scratchpad against the frozen snapshot."""
        # An unauthorized recorder write must be dropped, never "corrected" in place.
        self.rejected = {
            key: reason
            for key, reason in self.rejected.items()
            if self.notepad.sticky_definitions.get(key, {}).get("owner") != "recorder"
            and key != "__scratchpad__"
            and not key.startswith("reference:")
        }
        counts = Counter(item.topic for item in decision.updates)
        for item in decision.updates:
            topic = item.topic
            try:
                if counts[topic] > 1:
                    raise ValueError("Combine all changes for this topic into one patch.")
                value = item.merge(self.snapshot)
                self.notepad.validate_role_update("planner", topic, value)
                if topic in self.accepted and self.accepted[topic] != value:
                    raise ValueError("Already staged. Omit this topic.")
            except ValueError as exc:
                self.rejected[topic] = str(exc)
            else:
                self.accepted[topic] = value
                self.rejected.pop(topic, None)

        ref_counts = Counter(_reference_key(item) for item in decision.reference_updates)
        for item in decision.reference_updates:
            ref_key = _reference_key(item)
            reject_key = f"reference:{item.kind}:{item.name}"
            try:
                if ref_counts[ref_key] > 1:
                    raise ValueError("Combine all changes for this reference into one update.")
                if not _has_reference_changes(item):
                    raise ValueError("Supply at least one non-empty field to update this reference.")
                if ref_key in self.accepted_references and self.accepted_references[ref_key] != item:
                    raise ValueError("Already staged. Omit this reference.")
            except ValueError as exc:
                self.rejected[reject_key] = str(exc)
            else:
                self.accepted_references[ref_key] = item
                self.rejected.pop(reject_key, None)

        if decision.scratchpad is not None:
            if len(decision.scratchpad) > self.scratchpad_character_limit:
                self.rejected["__scratchpad__"] = (
                    f"Scratchpad uses {len(decision.scratchpad)} of "
                    f"{self.scratchpad_character_limit} characters. Shorten and consolidate it."
                )
            else:
                self.scratchpad = decision.scratchpad
                self.scratchpad_accepted = True
                self.rejected.pop("__scratchpad__", None)

        if self.rejected:
            raise ValueError(json.dumps(self.rejected, ensure_ascii=False))
        return dict(self.accepted)

    def staged_reference_updates(self) -> tuple[CanonicalReferenceUpdate, ...]:
        """Return validated reference updates in insertion order."""
        return tuple(self.accepted_references.values())
