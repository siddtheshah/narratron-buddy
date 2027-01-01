"""Validated content passed between story roles, separate from routing metadata."""

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator
from typing import Literal

from components.notepad import MAX_STICKY_NOTE_INFO_CHARS
from game_engine.game_runtime import GameAction


class ProposedFactChange(BaseModel):
    """A responder claim for reconciliation, never an authorized state mutation."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    topic: str = Field(min_length=1, max_length=100)
    info: str = Field(
        min_length=1,
        max_length=2000,
        description=(
            "Proposed complete sticky value; encode field-backed notes as JSON. "
            f"Keep concise (target <= {MAX_STICKY_NOTE_INFO_CHARS} chars)."
        ),
    )
    evidence: str = Field(
        min_length=1,
        max_length=1000,
        description="Resolved outcome, actual dice result, or game receipt supporting the change.",
    )


class PlanningRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    reason: str = Field(min_length=1, max_length=500)


class NarrationRequest(BaseModel):
    """A recorder request for the responder to narrate a significant game development."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    user_action: str = Field(min_length=1, max_length=2000)
    nudge: str = Field(default="", max_length=1000)
    brief: str = Field(default="", max_length=4000)


class CommittedGameReceipt(BaseModel):
    """A validated game action and the state snapshot produced when it committed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(min_length=1)
    parent_event_id: str = Field(min_length=1)
    action_id: str = Field(min_length=1)
    actor: Literal["player", "narratron"] = "narratron"
    source_revision: int = Field(ge=0)
    action: GameAction
    receipt: dict[str, JsonValue]


class CanonicalReferenceUpdate(BaseModel):
    """An explicit recorder-owned upsert of established character or scene facts."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["player", "character", "scene"]
    name: str = Field(min_length=1)
    description: str = ""
    personality: str = ""
    motivation: str = ""
    quirk: str = ""
    gender: Literal["male", "female", "nonbinary"] | None = None
    voice_tags: list[str] = Field(default_factory=list)


class GameControlDecision(BaseModel):
    """The game-control outcome selected by PlayerGameModule or NarratronGameModule."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    game_actions: tuple[GameAction, ...] = ()
    narration_request: NarrationRequest | None = None
    narrative_brief: str | None = Field(default=None, max_length=4000)
    reason: str = Field(default="Routine mechanical action.", min_length=1, max_length=1000)
    factual_updates: dict[str, str] = Field(default_factory=dict)
    reference_updates: tuple[CanonicalReferenceUpdate, ...] = ()

    @field_validator("narrative_brief")
    @classmethod
    def _normalize_narrative_brief(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned if cleaned else None


class GameControlOutcome(BaseModel):
    """Durable result of a PlayerGameModule or NarratronGameModule stage."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(min_length=1)
    stage: Literal["player_game", "narratron_game"] = "narratron_game"
    player_recorded_revision: int = Field(default=0, ge=0)
    player_receipts: tuple[CommittedGameReceipt, ...] = ()
    narratron_receipts: tuple[CommittedGameReceipt, ...] = ()
    final_recorded_revision: int = Field(default=0, ge=0)
    narration_request: NarrationRequest | None = None
    narrative_brief: str | None = None
    narration_triggered: bool = False
