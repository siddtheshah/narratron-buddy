"""Provider-neutral contract for low-latency structured decisions (predicate, choice, score)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field, JsonValue, TypeAdapter, ValidationError

MAX_DECISION_QUESTIONS = 400
MAX_CHOICE_OPTIONS = 255


class DecisionProviderError(RuntimeError):
    """A provider-normalized decision failure safe to show in diagnostics."""


@dataclass(frozen=True)
class DecisionAttachment:
    """Binary evidence supplied alongside a decision input."""

    data: bytes
    mime_type: str

    def __post_init__(self) -> None:
        if not self.data:
            raise ValueError("Decision attachment data cannot be empty.")
        if not self.mime_type or not self.mime_type.strip():
            raise ValueError("Decision attachment mime_type cannot be empty.")


class DecisionWireAnswer(BaseModel):
    """Normalized wire representation of a single answer from a decisions endpoint."""

    type: Literal["predicate", "choice", "score"]
    name: str
    probability: float | None = None
    choice: str | None = None
    score: float | None = None
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = None


class DecisionAnswer(ABC):
    """Base class for typed decision answers with polymorphic accessors."""

    name: str
    answer_type: Literal["predicate", "choice", "score"]

    def as_predicate(self) -> PredicateAnswer:
        raise DecisionProviderError(
            f"Question '{self.name}' returned a '{self.answer_type}' answer, expected 'predicate'."
        )

    def as_choice(self) -> ChoiceAnswer:
        raise DecisionProviderError(
            f"Question '{self.name}' returned a '{self.answer_type}' answer, expected 'choice'."
        )

    def as_score(self) -> ScoreAnswer:
        raise DecisionProviderError(
            f"Question '{self.name}' returned a '{self.answer_type}' answer, expected 'score'."
        )

    @abstractmethod
    def to_dict(self) -> dict[str, JsonValue]:
        """Serialize the typed answer to a JSON-compatible dictionary."""


@dataclass(frozen=True)
class PredicateAnswer(DecisionAnswer):
    """Probability estimate in [0.0, 1.0] for whether a condition holds."""

    name: str
    probability: float
    answer_type: Literal["predicate", "choice", "score"] = field(default="predicate", init=False)

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("PredicateAnswer name cannot be empty.")
        if self.probability < 0.0 or self.probability > 1.0:
            raise ValueError(
                f"PredicateAnswer probability for '{self.name}' must be between 0.0 and 1.0, got {self.probability}."
            )

    def passed(self, threshold: float = 0.5) -> bool:
        if threshold < 0.0 or threshold > 1.0:
            raise ValueError("Predicate threshold must be between 0.0 and 1.0.")
        return self.probability >= threshold

    def as_predicate(self) -> PredicateAnswer:
        return self

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "type": "predicate",
            "name": self.name,
            "probability": self.probability,
            "passed": self.passed(0.5),
        }


@dataclass(frozen=True)
class ChoiceAnswer(DecisionAnswer):
    """Selected option and probability distribution over discrete choices."""

    name: str
    choice: str
    probabilities: Mapping[str, float] = field(default_factory=dict)
    confidence: float | None = None
    answer_type: Literal["predicate", "choice", "score"] = field(default="choice", init=False)

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("ChoiceAnswer name cannot be empty.")
        if not self.choice or not self.choice.strip():
            raise ValueError(f"ChoiceAnswer choice for '{self.name}' cannot be empty.")
        if self.confidence is not None and (self.confidence < 0.0 or self.confidence > 1.0):
            raise ValueError(
                f"ChoiceAnswer confidence for '{self.name}' must be between 0.0 and 1.0, got {self.confidence}."
            )
        for option, prob in self.probabilities.items():
            if prob < 0.0 or prob > 1.0:
                raise ValueError(
                    f"ChoiceAnswer probability for option '{option}' in '{self.name}' must be between 0.0 and 1.0."
                )

    def as_choice(self) -> ChoiceAnswer:
        return self

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "type": "choice",
            "name": self.name,
            "choice": self.choice,
            "probabilities": {k: float(v) for k, v in self.probabilities.items()},
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class ScoreAnswer(DecisionAnswer):
    """Probability-weighted score across ordered rubric levels."""

    name: str
    score: float
    probabilities: Mapping[str, float] = field(default_factory=dict)
    confidence: float | None = None
    answer_type: Literal["predicate", "choice", "score"] = field(default="score", init=False)

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("ScoreAnswer name cannot be empty.")
        if self.confidence is not None and (self.confidence < 0.0 or self.confidence > 1.0):
            raise ValueError(
                f"ScoreAnswer confidence for '{self.name}' must be between 0.0 and 1.0, got {self.confidence}."
            )
        for level, prob in self.probabilities.items():
            if prob < 0.0 or prob > 1.0:
                raise ValueError(
                    f"ScoreAnswer probability for level '{level}' in '{self.name}' must be between 0.0 and 1.0."
                )

    def as_score(self) -> ScoreAnswer:
        return self

    def to_dict(self) -> dict[str, JsonValue]:
        return {
            "type": "score",
            "name": self.name,
            "score": self.score,
            "probabilities": {k: float(v) for k, v in self.probabilities.items()},
            "confidence": self.confidence,
        }


class DecisionQuestion(ABC):
    """A typed question evaluated against shared decision evidence."""

    name: str
    instructions: str
    question_type: Literal["predicate", "choice", "score"]

    @abstractmethod
    def to_wire_dict(self) -> dict[str, JsonValue]:
        """Serialize question to the OpenAI Decisions API wire format."""

    @abstractmethod
    def to_gemini_wire_dict(self) -> dict[str, JsonValue]:
        """Serialize question to the Gemini Decisions API (/v1beta/decisions) wire format."""

    def normalize_gemini_probabilities(
        self, raw_probabilities: Mapping[str, float]
    ) -> dict[str, float]:
        """Map Gemini Decisions API probability keys to provider-neutral labels."""
        return {str(key): float(prob) for key, prob in raw_probabilities.items()}

    @abstractmethod
    def parse_wire_answer(self, raw: DecisionWireAnswer) -> DecisionAnswer:
        """Validate and convert a wire answer into a typed DecisionAnswer."""

    @abstractmethod
    def to_json_schema_property(self) -> dict[str, JsonValue]:
        """Build a JSON Schema property definition for generative structured-output baselines."""

    @abstractmethod
    def parse_structured_json_value(self, raw_value: JsonValue) -> DecisionAnswer:
        """Convert a generative JSON field value into a typed DecisionAnswer."""


@dataclass(frozen=True)
class PredicateQuestion(DecisionQuestion):
    """Evaluates whether a condition holds and returns a probability in [0.0, 1.0]."""

    name: str
    instructions: str
    question_type: Literal["predicate", "choice", "score"] = field(default="predicate", init=False)

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("PredicateQuestion name cannot be empty.")
        if not self.instructions or not self.instructions.strip():
            raise ValueError(f"PredicateQuestion '{self.name}' instructions cannot be empty.")

    def to_wire_dict(self) -> dict[str, JsonValue]:
        return {
            "type": "predicate",
            "name": self.name,
            "instructions": self.instructions,
        }

    def to_gemini_wire_dict(self) -> dict[str, JsonValue]:
        return {
            "type": "noul",
            "instructions": self.instructions,
        }

    def parse_wire_answer(self, raw: DecisionWireAnswer) -> PredicateAnswer:
        if raw.type != "predicate":
            raise DecisionProviderError(
                f"Expected 'predicate' answer for question '{self.name}', got '{raw.type}'."
            )
        if raw.probability is None:
            raise DecisionProviderError(
                f"Predicate answer for question '{self.name}' is missing 'probability'."
            )
        try:
            return PredicateAnswer(name=self.name, probability=raw.probability)
        except ValueError as exc:
            raise DecisionProviderError(str(exc)) from exc

    def to_json_schema_property(self) -> dict[str, JsonValue]:
        return {
            "type": "number",
            "description": f"{self.instructions} Return a probability between 0.0 and 1.0.",
        }

    def parse_structured_json_value(self, raw_value: JsonValue) -> PredicateAnswer:
        try:
            prob = TypeAdapter(float).validate_python(raw_value)
            return PredicateAnswer(name=self.name, probability=prob)
        except (ValidationError, ValueError) as exc:
            raise DecisionProviderError(
                f"Invalid predicate probability for '{self.name}': {exc}"
            ) from exc


@dataclass(frozen=True)
class ChoiceQuestion(DecisionQuestion):
    """Selects one option from a bounded set of discrete choices."""

    name: str
    instructions: str
    choices: Sequence[str]
    question_type: Literal["predicate", "choice", "score"] = field(default="choice", init=False)

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("ChoiceQuestion name cannot be empty.")
        if not self.instructions or not self.instructions.strip():
            raise ValueError(f"ChoiceQuestion '{self.name}' instructions cannot be empty.")
        if len(self.choices) < 2:
            raise ValueError(f"ChoiceQuestion '{self.name}' requires at least 2 choices.")
        if len(self.choices) > MAX_CHOICE_OPTIONS:
            raise ValueError(
                f"ChoiceQuestion '{self.name}' supports at most {MAX_CHOICE_OPTIONS} choices."
            )
        normalized = [choice.strip() for choice in self.choices]
        if any(not choice for choice in normalized):
            raise ValueError(f"ChoiceQuestion '{self.name}' cannot contain empty choice strings.")
        if len(set(normalized)) != len(normalized):
            raise ValueError(f"ChoiceQuestion '{self.name}' choices must be unique.")
        object.__setattr__(self, "choices", tuple(normalized))

    def to_wire_dict(self) -> dict[str, JsonValue]:
        return {
            "type": "choice",
            "name": self.name,
            "instructions": self.instructions,
            "choices": [{"value": choice} for choice in self.choices],
        }

    def to_gemini_wire_dict(self) -> dict[str, JsonValue]:
        return {
            "type": "choice",
            "instructions": self.instructions,
            "criteria": {choice: choice for choice in self.choices},
        }

    def parse_wire_answer(self, raw: DecisionWireAnswer) -> ChoiceAnswer:
        if raw.type != "choice":
            raise DecisionProviderError(
                f"Expected 'choice' answer for question '{self.name}', got '{raw.type}'."
            )
        if raw.choice is None or not raw.choice.strip():
            raise DecisionProviderError(
                f"Choice answer for question '{self.name}' is missing 'choice'."
            )
        if raw.choice not in self.choices:
            raise DecisionProviderError(
                f"Choice answer '{raw.choice}' for question '{self.name}' is not in allowed choices {list(self.choices)}."
            )
        try:
            return ChoiceAnswer(
                name=self.name,
                choice=raw.choice,
                probabilities=dict(raw.probabilities),
                confidence=raw.confidence,
            )
        except ValueError as exc:
            raise DecisionProviderError(str(exc)) from exc

    def to_json_schema_property(self) -> dict[str, JsonValue]:
        return {
            "type": "string",
            "enum": list(self.choices),
            "description": self.instructions,
        }

    def parse_structured_json_value(self, raw_value: JsonValue) -> ChoiceAnswer:
        try:
            choice_str = TypeAdapter(str).validate_python(raw_value)
        except ValidationError as exc:
            raise DecisionProviderError(
                f"Invalid choice value for '{self.name}': {exc}"
            ) from exc
        if choice_str not in self.choices:
            raise DecisionProviderError(
                f"Choice answer '{choice_str}' for question '{self.name}' is not in allowed choices {list(self.choices)}."
            )
        return ChoiceAnswer(
            name=self.name,
            choice=choice_str,
            probabilities={opt: (1.0 if opt == choice_str else 0.0) for opt in self.choices},
            confidence=1.0,
        )


@dataclass(frozen=True)
class ScoreQuestion(DecisionQuestion):
    """Rates an input against an ordered rubric of levels."""

    name: str
    instructions: str
    levels: Sequence[str]
    level_descriptions: Mapping[str, str] | None = None
    question_type: Literal["predicate", "choice", "score"] = field(default="score", init=False)

    def __post_init__(self) -> None:
        if not self.name or not self.name.strip():
            raise ValueError("ScoreQuestion name cannot be empty.")
        if not self.instructions or not self.instructions.strip():
            raise ValueError(f"ScoreQuestion '{self.name}' instructions cannot be empty.")
        if len(self.levels) < 2:
            raise ValueError(f"ScoreQuestion '{self.name}' requires at least 2 rubric levels.")
        if len(self.levels) > 10:
            raise ValueError(f"ScoreQuestion '{self.name}' supports at most 10 rubric levels.")
        normalized = [level.strip() for level in self.levels]
        if any(not level for level in normalized):
            raise ValueError(f"ScoreQuestion '{self.name}' cannot contain empty level names.")
        if len(set(normalized)) != len(normalized):
            raise ValueError(f"ScoreQuestion '{self.name}' levels must be unique.")
        object.__setattr__(self, "levels", tuple(normalized))

        if self.level_descriptions is not None:
            allowed = set(normalized)
            cleaned_descriptions: dict[str, str] = {}
            for key, desc in self.level_descriptions.items():
                clean_key = key.strip()
                clean_desc = desc.strip()
                if clean_key not in allowed:
                    raise ValueError(
                        f"ScoreQuestion '{self.name}' level_descriptions key '{clean_key}' is not in levels."
                    )
                if not clean_desc:
                    raise ValueError(
                        f"ScoreQuestion '{self.name}' description for level '{clean_key}' cannot be empty."
                    )
                cleaned_descriptions[clean_key] = clean_desc
            object.__setattr__(self, "level_descriptions", cleaned_descriptions)

    def to_wire_dict(self) -> dict[str, JsonValue]:
        if self.level_descriptions is not None:
            wire_levels: list[JsonValue] = [
                {
                    "label": level,
                    "description": self.level_descriptions.get(level, ""),
                }
                for level in self.levels
            ]
        else:
            wire_levels = [{"label": level} for level in self.levels]
        return {
            "type": "score",
            "name": self.name,
            "instructions": self.instructions,
            "levels": wire_levels,
        }

    def to_gemini_wire_dict(self) -> dict[str, JsonValue]:
        if self.level_descriptions is not None:
            criteria: list[JsonValue] = [
                f"{level}: {self.level_descriptions[level]}"
                if level in self.level_descriptions
                else level
                for level in self.levels
            ]
        else:
            criteria = list(self.levels)
        return {
            "type": "score",
            "instructions": self.instructions,
            "criteria": criteria,
        }

    def normalize_gemini_probabilities(
        self, raw_probabilities: Mapping[str, float]
    ) -> dict[str, float]:
        criteria_to_level: dict[str, str] = {}
        for idx, level in enumerate(self.levels):
            criteria_to_level[str(idx)] = level
            criteria_to_level[level] = level
            if self.level_descriptions is not None and level in self.level_descriptions:
                criteria_to_level[f"{level}: {self.level_descriptions[level]}"] = level
        normalized: dict[str, float] = {}
        for key, prob in raw_probabilities.items():
            mapped_key = criteria_to_level.get(key, key)
            normalized[mapped_key] = float(prob)
        return normalized

    def parse_wire_answer(self, raw: DecisionWireAnswer) -> ScoreAnswer:
        if raw.type != "score":
            raise DecisionProviderError(
                f"Expected 'score' answer for question '{self.name}', got '{raw.type}'."
            )
        if raw.score is None:
            raise DecisionProviderError(
                f"Score answer for question '{self.name}' is missing 'score'."
            )
        try:
            return ScoreAnswer(
                name=self.name,
                score=raw.score,
                probabilities=dict(raw.probabilities),
                confidence=raw.confidence,
            )
        except ValueError as exc:
            raise DecisionProviderError(str(exc)) from exc

    def to_json_schema_property(self) -> dict[str, JsonValue]:
        scale_summary = ", ".join(f"{idx}={lvl}" for idx, lvl in enumerate(self.levels))
        return {
            "type": "number",
            "description": (
                f"{self.instructions} Return a numeric score from 0.0 to {len(self.levels) - 1}.0 "
                f"across rubric levels ({scale_summary})."
            ),
        }

    def parse_structured_json_value(self, raw_value: JsonValue) -> ScoreAnswer:
        raw_str = str(raw_value).strip()
        if raw_str in self.levels:
            level_idx = float(self.levels.index(raw_str))
            return ScoreAnswer(
                name=self.name,
                score=level_idx,
                probabilities={lvl: (1.0 if lvl == raw_str else 0.0) for lvl in self.levels},
                confidence=1.0,
            )
        try:
            score_val = TypeAdapter(float).validate_python(raw_value)
            return ScoreAnswer(
                name=self.name,
                score=score_val,
                probabilities={lvl: 0.0 for lvl in self.levels},
                confidence=1.0,
            )
        except (ValidationError, ValueError) as exc:
            raise DecisionProviderError(
                f"Invalid score value for '{self.name}': {exc}"
            ) from exc


@dataclass(frozen=True)
class DecisionRequest:
    """Batch of 1 to 400 typed questions evaluated against shared input evidence."""

    input_text: str
    questions: Sequence[DecisionQuestion]
    model: str | None = None
    attachments: Sequence[DecisionAttachment] = ()

    def __post_init__(self) -> None:
        if not self.input_text or not self.input_text.strip():
            raise ValueError("DecisionRequest input_text cannot be empty.")
        if not self.questions:
            raise ValueError("DecisionRequest requires at least one question.")
        if len(self.questions) > MAX_DECISION_QUESTIONS:
            raise ValueError(
                f"DecisionRequest supports at most {MAX_DECISION_QUESTIONS} questions per request."
            )
        seen_names: set[str] = set()
        for question in self.questions:
            if question.name in seen_names:
                raise ValueError(f"Duplicate question name in DecisionRequest: '{question.name}'.")
            seen_names.add(question.name)
        object.__setattr__(self, "questions", tuple(self.questions))
        object.__setattr__(self, "attachments", tuple(self.attachments))


@dataclass(frozen=True)
class DecisionResult:
    """Typed answers keyed by question name from a single decision evaluation."""

    provider: str
    model: str
    answers: Mapping[str, DecisionAnswer]
    request_id: str | None = None
    usage: Mapping[str, JsonValue] = field(default_factory=dict)

    def get_answer(self, name: str) -> DecisionAnswer:
        if name not in self.answers:
            raise DecisionProviderError(f"DecisionResult does not contain an answer for '{name}'.")
        return self.answers[name]

    def get_predicate(self, name: str) -> PredicateAnswer:
        return self.get_answer(name).as_predicate()

    def get_choice(self, name: str) -> ChoiceAnswer:
        return self.get_answer(name).as_choice()

    def get_score(self, name: str) -> ScoreAnswer:
        return self.get_answer(name).as_score()


class DecisionProvider(ABC):
    """An adapter that evaluates structured decision questions against shared evidence."""

    id: str
    display_name: str
    model: str

    @abstractmethod
    def decide(self, request: DecisionRequest) -> DecisionResult:
        """Evaluate all questions in ``request`` or raise :class:`DecisionProviderError`."""

    def check_predicate(
        self,
        input_text: str,
        instructions: str,
        *,
        name: str = "decision",
        model: str | None = None,
        attachments: Sequence[DecisionAttachment] = (),
    ) -> PredicateAnswer:
        """Convenience helper to evaluate a single predicate question."""
        result = self.decide(
            DecisionRequest(
                input_text=input_text,
                questions=(PredicateQuestion(name=name, instructions=instructions),),
                model=model,
                attachments=attachments,
            )
        )
        return result.get_predicate(name)

    def choose(
        self,
        input_text: str,
        instructions: str,
        choices: Sequence[str],
        *,
        name: str = "decision",
        model: str | None = None,
        attachments: Sequence[DecisionAttachment] = (),
    ) -> ChoiceAnswer:
        """Convenience helper to evaluate a single multiple-choice question."""
        result = self.decide(
            DecisionRequest(
                input_text=input_text,
                questions=(ChoiceQuestion(name=name, instructions=instructions, choices=choices),),
                model=model,
                attachments=attachments,
            )
        )
        return result.get_choice(name)

    def score(
        self,
        input_text: str,
        instructions: str,
        levels: Sequence[str],
        *,
        level_descriptions: Mapping[str, str] | None = None,
        name: str = "decision",
        model: str | None = None,
        attachments: Sequence[DecisionAttachment] = (),
    ) -> ScoreAnswer:
        """Convenience helper to evaluate a single rubric score question."""
        result = self.decide(
            DecisionRequest(
                input_text=input_text,
                questions=(
                    ScoreQuestion(
                        name=name,
                        instructions=instructions,
                        levels=levels,
                        level_descriptions=level_descriptions,
                    ),
                ),
                model=model,
                attachments=attachments,
            )
        )
        return result.get_score(name)
