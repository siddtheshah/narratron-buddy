"""Structured factual deltas. Only fully validated batches enter the story journal."""

from collections import Counter
from dataclasses import dataclass, field
import json

from pydantic import BaseModel, ConfigDict, Field

from components.notepad import NoteSnapshot, Notepad
from components.story.story_handoffs import CanonicalReferenceUpdate, GameControlDecision


class FieldPatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(min_length=1)
    value: str = Field(min_length=1)


class NotePatch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    topic: str = Field(min_length=1)
    fields: list[FieldPatch] = Field(default_factory=list)
    text: str | None = None

    def merge(self, snapshot: NoteSnapshot) -> str:
        original = snapshot.structured_notes.get(self.topic)
        if type(original) is not dict:
            if self.fields or not self.text:
                raise ValueError("Supply only text for a single-value note.")
            return self.text
        if self.text is not None or not self.fields:
            raise ValueError("Supply only changed fields for a structured note.")
        changes = {patch.name: patch.value for patch in self.fields}
        if len(changes) != len(self.fields) or not changes.keys() <= original.keys():
            raise ValueError(f"Use each field at most once. Allowed fields: {', '.join(original)}")
        return json.dumps(original | changes, ensure_ascii=False, separators=(",", ":"))


class RecorderDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    updates: list[NotePatch]
    reference_updates: list[CanonicalReferenceUpdate]


@dataclass
class RecorderBatch:
    """Retain accepted topics across repairs without publishing partial state."""

    notepad: Notepad
    snapshot: NoteSnapshot
    accepted: dict[str, str] = field(default_factory=dict)
    rejected: dict[str, str] = field(default_factory=dict)
    references: tuple[CanonicalReferenceUpdate, ...] | None = None

    def validate(self, decision: RecorderDecision) -> GameControlDecision:
        if self.references is None:
            self.references = tuple(decision.reference_updates)
        elif decision.reference_updates and tuple(decision.reference_updates) != self.references:
            raise ValueError("Reference updates already staged. Return reference_updates=[].")
        # An unauthorized planner write must be dropped, never "corrected" in place.
        self.rejected = {
            key: reason for key, reason in self.rejected.items()
            if self.notepad.sticky_definitions.get(key, {}).get("owner") != "planner"
        }
        counts = Counter(item.topic for item in decision.updates)
        for item in decision.updates:
            topic = item.topic
            try:
                if counts[topic] > 1:
                    raise ValueError("Combine all changes into one patch.")
                value = item.merge(self.snapshot)
                self.notepad.validate_role_update("recorder", topic, value)
                if topic in self.accepted and self.accepted[topic] != value:
                    raise ValueError("Already staged. Omit this topic.")
            except ValueError as exc:
                self.rejected[topic] = str(exc)
            else:
                self.accepted[topic] = value
                self.rejected.pop(topic, None)
        if self.rejected:
            raise ValueError(json.dumps(self.rejected, ensure_ascii=False))
        # Keep the persisted handoff compatible with pending pre-migration turns.
        return GameControlDecision(
            reason="Validated recorder batch", factual_updates=self.accepted, reference_updates=self.references,
        )
