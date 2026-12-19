"""Structured planner deltas and private scratchpad carryover validation."""

from collections import Counter
from dataclasses import dataclass, field
import json

from pydantic import BaseModel, ConfigDict, Field

from components.notepad import NoteSnapshot, Notepad
from components.story.recorder_batch import NotePatch


class PlannerDecision(BaseModel):
    """Single-pass planner output: note patches plus optional private scratchpad replacement."""

    model_config = ConfigDict(extra="forbid")
    updates: list[NotePatch] = Field(default_factory=list)
    scratchpad: str | None = None
    read_lore: list[str] = Field(default_factory=list)
    search_lore: list[str] = Field(default_factory=list)
    done: bool = True


@dataclass
class PlannerBatch:
    """Retain accepted planner topics across repairs without publishing partial state."""

    notepad: Notepad
    snapshot: NoteSnapshot
    scratchpad_character_limit: int
    accepted: dict[str, str] = field(default_factory=dict)
    rejected: dict[str, str] = field(default_factory=dict)
    scratchpad: str | None = None
    scratchpad_accepted: bool = False

    def validate(self, decision: PlannerDecision) -> dict[str, str]:
        """Validate one attempt's patches and optional scratchpad against the frozen snapshot."""
        # An unauthorized recorder write must be dropped, never "corrected" in place.
        self.rejected = {
            key: reason
            for key, reason in self.rejected.items()
            if self.notepad.sticky_definitions.get(key, {}).get("owner") != "recorder"
            and key != "__scratchpad__"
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
