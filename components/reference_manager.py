"""Shared character state and session character and scene imagery."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import uuid
from collections.abc import Generator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Lock, Thread
from time import monotonic
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Optional, Protocol, Sequence, Union

from PIL import Image
import yaml

from jinja2 import Template
from pydantic import BaseModel, Field, field_validator, model_validator

from providers import (
    ChoiceQuestion,
    DecisionProvider,
    DecisionQuestion,
    DecisionRequest,
    ImageGenerationRequest,
    ImageProvider,
    ImageProviderError,
    ImageReference,
    PredicateQuestion,
    SpeechProvider,
    TextResponseProvider,
    TextResponseRequest,
)
from providers.image_provider import ImageReferenceKind
from components.canvas.story_state import CharacterState, PlayerCharacterState, StoryState
from components.reference_reconciler import ReferenceCandidate, ReferenceReconciler
from services.quirk_service import get_quirk_generator_service
from components.notepad import Notepad
from components.theater_manager import Theater
from utils.image_utils import (
    embed_image_metadata,
    extract_image_metadata_description,
    extract_image_metadata_title,
    extract_image_prompt,
)

from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from components.canvas_state import CanvasStateManager

logger = logging.getLogger(__name__)

DEFAULT_MAX_ACTIVE_CHARACTERS = 5
MAX_ACTIVE_CHARACTERS = 10
SUPPORTED_VOICE_TAGS = {"male", "female", "nonbinary"}
SUPPORTED_PITCH_TAGS = {"low", "medium", "high"}
IMAGE_EXTENSIONS: set[str] = {".png", ".jpg", ".jpeg", ".webp"}
REFERENCE_IMAGE_REGENERATION_THRESHOLD: float = 0.80


def parse_iteration_number(stem_or_filename: str) -> int | None:
    """Parse numeric iteration from a filename or stem (e.g. '1', '02', 'iteration_3')."""
    stem = Path(stem_or_filename).stem.strip()
    if stem.isdigit():
        return int(stem)
    match = re.search(r"(?:^|[\D_])(\d+)(?:$|[\D_])", stem)
    if match is not None:
        return int(match.group(1))
    return None


def get_character_folder_name(name: str) -> str:
    """Produce a filesystem-safe folder name for character references."""
    clean = re.sub(r'[<>:"/\\|?*]', '_', str(name or "")).strip()
    clean = re.sub(r"\s+", "_", clean).strip("_")
    return clean or "character"


def get_character_reference_dir(reference_dir: Path | str, name: str) -> Path:
    """Return the directory under reference_dir for the character's reference iterations."""
    ref_path = Path(reference_dir)
    folder_name = get_character_folder_name(name)
    raw_name = str(name or "").strip()
    for candidate in (folder_name, raw_name):
        if candidate:
            candidate_dir = ref_path / candidate
            if candidate_dir.is_dir():
                return candidate_dir
    return ref_path / folder_name


def get_character_iteration_files(char_dir: Path) -> list[tuple[int, Path]]:
    """Return all image iteration files in char_dir sorted by iteration number."""
    if not char_dir.is_dir():
        return []
    iterations: list[tuple[int, Path]] = []
    for item in char_dir.iterdir():
        if item.is_file() and item.suffix.lower() in IMAGE_EXTENSIONS:
            num = parse_iteration_number(item.name)
            if num is not None:
                iterations.append((num, item))
            else:
                iterations.append((0, item))
    iterations.sort(key=lambda t: (t[0], t[1].stat().st_mtime if t[1].exists() else 0.0))
    return iterations


def get_latest_iteration_file(char_dir: Path) -> Path | None:
    """Return the file path of the highest iteration in char_dir, if any."""
    iterations = get_character_iteration_files(char_dir)
    return iterations[-1][1] if iterations else None


def get_next_iteration_number(char_dir: Path) -> int:
    """Return the next numeric iteration index for char_dir."""
    iterations = get_character_iteration_files(char_dir)
    if not iterations:
        return 1
    max_num = max(num for num, _ in iterations)
    return max_num + 1 if max_num >= 1 else 1


class SceneTraits(BaseModel):
    """Scene description stored beside authored or updated scene imagery."""

    description: str = ""


def _voice_tag_gender(tags: list[str]) -> str:
    """Return the explicit or legacy gender represented by voice tags."""
    for tag in tags:
        if tag in SUPPORTED_VOICE_TAGS:
            return tag
        if tag.startswith("gender=") and tag.removeprefix("gender=") in SUPPORTED_VOICE_TAGS:
            return tag.removeprefix("gender=")
    return ""


class CharacterTraits(BaseModel):
    """Authored or session-owned traits stored beside a character's portraits."""

    description: str = ""
    personality: str = ""
    motivation: str = ""
    quirk: str = ""
    gender: Literal["male", "female", "nonbinary"] | None = None
    voice_tags: list[str] = Field(default_factory=list)

    @field_validator("gender", mode="before")
    @classmethod
    def _normalize_gender(cls, value: object) -> object:
        if not value:
            return None
        if type(value) is str:
            clean = value.strip().lower().replace("-", "")
            if clean.startswith("gender="):
                clean = clean.removeprefix("gender=")
            elif clean.startswith("gender:"):
                clean = clean.removeprefix("gender:")
            if clean in ("nb", "nonbinary"):
                return "nonbinary"
            if clean in ("male", "female"):
                return clean
            if clean in ("man", "boy"):
                return "male"
            if clean in ("woman", "girl"):
                return "female"
        return value

    @model_validator(mode="after")
    def _extract_gender_from_voice_tags(self) -> CharacterTraits:
        if self.gender is None and self.voice_tags:
            inferred = _voice_tag_gender(self.voice_tags)
            if inferred in ("male", "female", "nonbinary"):
                self.gender = inferred  # type: ignore[assignment]
        return self


class Character(BaseModel):
    """Canonical persisted identity record for an adventure NPC.

    The manager owns this schema because voice and visual identity are
    lifecycle concerns, not details of one particular story responder.
    ``voice_id`` and image binding fields are assigned by ReferenceManager and
    survive subsequent character updates and session restoration.
    """

    name: str = Field(min_length=1, max_length=80)
    alias: str = ""
    gender: Literal["male", "female", "nonbinary"] = Field(
        description="Explicit voice-selection gender for this NPC."
    )
    description: str = ""
    personality: str = ""
    motivation: str = ""
    quirk: str = ""
    voice_type: str | None = None
    voice_tags: list[str] = Field(default_factory=list)
    voice_id: str | None = None
    image_reference: str | None = None
    image_reference_path: str | None = None
    image_reference_source: Literal["existing", "generated"] | None = None

    # Transitional mapping ergonomics for legacy callers. The object remains
    # the canonical Pydantic value; consumers should prefer attributes.
    def __getitem__(self, field: str) -> Any:
        return getattr(self, field)

    def __contains__(self, value: object) -> bool:
        if isinstance(value, str) and (value in type(self).model_fields or hasattr(self, value)):
            return True
        return str(value) in self.describe()

    def __eq__(self, other: object) -> bool:
        if isinstance(other, dict):
            return self.model_dump(exclude_none=True) == other
        return super().__eq__(other)

    def get(self, field: str, default: Any = None) -> Any:
        if hasattr(self, field):
            val = getattr(self, field)
            return default if val is None and default is not None else val
        return default

    def items(self):
        return self.model_dump(exclude_none=True).items()

    def keys(self):
        return self.model_dump(exclude_none=True).keys()

    def values(self):
        return self.model_dump(exclude_none=True).values()

    def __iter__(self):
        return iter(self.model_dump(exclude_none=True))

    def __len__(self) -> int:
        return len(self.model_dump(exclude_none=True))

    def describe(self) -> str:
        tags = f" [Voice: {', '.join(self.voice_tags)}]" if self.voice_tags else ""
        return f"Created character '{self.name}'. Personality: {self.personality}. Motivation: {self.motivation}. Quirk: {self.quirk}{tags}."

    def for_model_context(self) -> Character:
        """Expose character traits while keeping image bindings internal."""
        return self.model_copy(update={
            "image_reference": None, "image_reference_path": None, "image_reference_source": None,
        })

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        clean = re.sub(r"\s+", " ", str(value or "").strip())
        if not clean:
            raise ValueError("Character name cannot be empty.")
        return clean

    @field_validator("gender", mode="before")
    @classmethod
    def normalize_gender(cls, value: Any) -> str | None:
        if value is None or not str(value).strip():
            raise ValueError("Character gender must be male, female, or nonbinary.")
        normalized = str(value).strip().lower().replace("-", "")
        aliases = {"m": "male", "man": "male", "f": "female", "woman": "female", "nb": "nonbinary"}
        return aliases.get(normalized, normalized)

    @model_validator(mode="before")
    @classmethod
    def _coerce_character_inputs(cls, data: object) -> object:
        if isinstance(data, dict):
            d = dict(data)
            name = str(d.get("name") or "").strip()
            if not d.get("alias") and name:
                d["alias"] = re.sub(r"[^a-zA-Z0-9]+", "_", name.lower()).strip("_")
            if "voice_tags" in d and isinstance(d["voice_tags"], str):
                d["voice_tags"] = [t.strip() for t in d["voice_tags"].split(",") if t.strip()]
            if not d.get("gender"):
                raw_tags = d.get("voice_tags", d.get("voice_type"))
                clean_tags = normalize_voice_tags(raw_tags)
                tag_g = _voice_tag_gender(clean_tags)
                if tag_g:
                    d["gender"] = tag_g
            if not d.get("image_reference") and d.get("reference_image"):
                d["image_reference"] = d.get("reference_image")
            d["voice_type"] = None
            return d
        return data

    @model_validator(mode="after")
    def include_gender_voice_tag(self) -> "Character":
        if not self.voice_tags:
            self.voice_tags = [self.gender]
        elif self.gender not in self.voice_tags:
            self.voice_tags.insert(0, self.gender)
        return self


class PlayerCharacter(BaseModel):
    """Canonical persisted identity and visual reference for the player character.

    The manager owns this schema to canonically manage the image reference and
    identity of the player character across story modules.
    The schema consists of image description, reference, and name.
    """

    name: str = Field(default="", max_length=80)
    reference: str | None = Field(
        default=None,
        description="Canonical image reference alias or path for the player character.",
    )
    image_description: str = Field(
        default="",
        description="Visual appearance description used to generate or match image references.",
    )
    reference_path: str | None = None
    reference_source: Literal["existing", "generated"] | None = None

    # Transitional mapping ergonomics for legacy / dict callers
    def __getitem__(self, field: str) -> Any:
        return getattr(self, field)

    def __contains__(self, value: object) -> bool:
        if isinstance(value, str) and (value in type(self).model_fields or hasattr(self, value)):
            return True
        return str(value) in self.describe()

    def __eq__(self, other: object) -> bool:
        if isinstance(other, dict):
            return self.model_dump(exclude_none=True) == other
        return super().__eq__(other)

    def get(self, field: str, default: Any = None) -> Any:
        if hasattr(self, field):
            val = getattr(self, field)
            return default if val is None and default is not None else val
        return default

    def items(self):
        return self.model_dump(exclude_none=True).items()

    def keys(self):
        return self.model_dump(exclude_none=True).keys()

    def values(self):
        return self.model_dump(exclude_none=True).values()

    def __iter__(self):
        return iter(self.model_dump(exclude_none=True))

    def __len__(self) -> int:
        return len(self.model_dump(exclude_none=True))

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            if "image_description" not in d and "description" in d:
                d["image_description"] = str(d.get("description") or "")
            if "reference" not in d and "image_reference" in d:
                d["reference"] = d.get("image_reference")
            return d
        return data

    @property
    def description(self) -> str:
        return self.image_description

    @property
    def image_reference(self) -> str | None:
        return self.reference

    def describe(self) -> str:
        parts = [f"Player Character: '{self.name or 'Unnamed Explorer'}'"]
        if self.image_description:
            parts.append(f"Visual: {self.image_description}")
        return " | ".join(parts)

    def for_model_context(self) -> PlayerCharacter:
        """Expose player identity while keeping image bindings internal."""
        return self.model_copy(update={
            "reference": None, "reference_path": None, "reference_source": None,
        })


class GeneratedCharacterProfile(BaseModel):
    personality: str = ""
    motivation: str = ""
    gender: Optional[str] = None
    voice_tags: list[str] = Field(default_factory=list)


class CharacterLookupResult(BaseModel):
    """Structured result returned by character lookup queries."""

    query: str = ""
    characters: list[Character] = Field(default_factory=list)
    player: PlayerCharacter | None = None

    def for_model_context(self) -> CharacterLookupResult:
        """Return a model-facing result without portrait paths or aliases."""
        return self.model_copy(update={
            "characters": [character.for_model_context() for character in self.characters],
            "player": self.player.for_model_context() if self.player is not None else None,
        })

    @property
    def total_count(self) -> int:
        return len(self.characters) + (1 if self.player is not None else 0)

    def get_character_references(self) -> list[str]:
        """Return unique image references for all matched characters and player."""
        references: list[str] = []
        if self.player is not None:
            if self.player.reference and str(self.player.reference).strip():
                references.append(str(self.player.reference).strip())
            if self.player.reference_path and str(self.player.reference_path).strip():
                references.append(str(self.player.reference_path).strip())

        for character in self.characters:
            if character.image_reference and str(character.image_reference).strip():
                references.append(str(character.image_reference).strip())
            if character.image_reference_path and str(character.image_reference_path).strip():
                references.append(str(character.image_reference_path).strip())
        return references

    def describe(self) -> str:
        """Formatted human-readable description of lookup results."""
        if not self.characters and self.player is None:
            if self.query:
                return f"No characters matching '{self.query}' found in known session characters."
            return "No characters have been encountered or introduced in this story yet."

        heading = (
            f"Characters matching '{self.query}':"
            if self.query
            else f"Characters encountered ({self.total_count} total):"
        )
        lines: list[str] = [heading]
        if self.player is not None:
            vis_info = f" Visual: {self.player.image_description}" if self.player.image_description else ""
            lines.append(f"- [Player Character] {self.player.name or 'Unnamed Explorer'}:{vis_info}")
        for character in self.characters:
            tags = (
                f" [Voice: {', '.join(character.voice_tags)}]"
                if character.voice_tags
                else ""
            )
            description = (
                f" ({character.description})" if character.description else ""
            )
            lines.append(
                f"- {character.name}{description}: Personality: {character.personality or 'N/A'}, "
                f"Motivation: {character.motivation or 'N/A'}, Quirk: {character.quirk or 'N/A'}{tags}"
            )
        return "\n".join(lines)

    def __str__(self) -> str:
        return self.describe()

    def __contains__(self, item: str) -> bool:
        return item in self.describe()


_CHARACTER_GEN_PROMPT_TEMPLATE = Template(
    """Character name: {{ name }}
{% if gender -%}
Character gender: {{ gender }}
{% endif -%}
{% if description -%}
Character concept/description: {{ description }}
{% endif -%}
Your sticky notes:
{% if elements -%}
{% for elem in elements -%}
- {{ elem.topic or elem.name }}: {{ elem.info or elem.content }}
{% endfor -%}
{% else -%}
(No active sticky notes)
{% endif -%}

Generate a compelling personality description, core motivation, explicit gender, and voice tags for this character in an adventure story experience.
The character's gender must be explicitly assigned: 'male', 'female', or 'nonbinary'.
Voice tags select a speech voice. Use tags in the form `type=value`, choosing only from this provider's supported values:
{{ voice_tag_options }}
Always include `gender=<gender>` in voice_tags. You may include additional applicable tags.
Return ONLY a JSON object with keys 'personality' (string), 'motivation' (string), 'gender' (string: 'male', 'female', or 'nonbinary'), and 'voice_tags' (list of strings)."""
)

_REF_SKIP_CRITERIA: str = (
    "Choose 'skip' for any tag that is NOT a specific, named entity warranting a persistent reference image. "
    "Always skip: "
    "(1) generic or unnamed roles/archetypes (e.g., 'guard', 'town guard', 'merchant', 'innkeeper', 'soldier', 'bandit'); "
    "(2) collective/plural groups or crowds (e.g., 'villagers', 'crowd', 'patrol', 'bandits', 'goblins'); "
    "(3) unnamed descriptive silhouettes or figures (e.g., 'hooded figure', 'mysterious stranger', 'old man', 'cloaked rider'); "
    "(4) unnamed animals, monsters, or background extras (e.g., 'goblin', 'wolf', 'horse', 'skeleton', 'passerby'). "
    "When in doubt, choose 'skip'."
)

_REF_CLASSIFICATION_PROMPT_TEMPLATE = Template(
    """Context:
{{ context }}

New reference tags found in the context:
{% for tag in tags -%}
- <{{ tag }}>
{% endfor %}

For each reference tag, classify it as exactly one of:
- "character": a specific, named individual (proper name, unique title + name, or explicitly recurring named creature/entity) that warrants a persistent portrait reference
- "scene": a specific, named location or distinct setting that warrants a reusable environment reference
- "skip": {{ skip_criteria }}

Also provide a brief visual description (1-2 sentences) derived from the context for each character or scene reference to guide image generation.

Return ONLY a JSON object in this format:
{
  "classifications": [
    {
      "name": "tag name",
      "type": "character",
      "description": "visual description"
    }
  ]
}"""
)


class RefClassificationItem(BaseModel):
    name: str
    type: str = "character"
    description: str = ""


class RefClassificationResult(BaseModel):
    classifications: list[RefClassificationItem] = Field(default_factory=list)



def normalize_voice_tags(
    tags: Any,
    supported_voice_tags: Mapping[str, tuple[str, ...]] | None = None,
) -> list[str]:
    """Normalize input into a unique list of supported voice tags."""
    if not tags:
        return []
    if isinstance(tags, str):
        candidates = []
        for tag in tags.split(","):
            clean_tag = tag.strip()
            if clean_tag:
                candidates.extend([clean_tag] if "=" in clean_tag else clean_tag.split())
    elif isinstance(tags, (list, tuple, set)):
        candidates = [str(tag).strip() for tag in tags if str(tag).strip()]
    else:
        candidates = [str(tags).strip()]

    alias_map = {"nb": "nonbinary", "nonbinary": "nonbinary", "male": "male", "female": "female"}
    seen = set()
    result = []
    supported = supported_voice_tags or {}
    for candidate in candidates:
        key, separator, value = candidate.partition("=")
        if separator:
            values = supported.get(key.strip())
            if values:
                match = next((item for item in values if item.lower() == value.strip().lower()), None)
                if match:
                    normalized = f"{key.strip()}={match}"
                    if normalized not in seen:
                        seen.add(normalized)
                        result.append(normalized)
            elif key.strip().lower() == "accent" and value.strip():
                clean_acc = value.strip()
                normalized = f"accent={clean_acc.lower()}"
                if normalized not in seen:
                    seen.add(normalized)
                    result.append(normalized)
            elif key.strip().lower() == "gender" and value.strip():
                mapped_g = alias_map.get(value.strip().lower().replace("-", ""))
                if mapped_g and mapped_g in SUPPORTED_VOICE_TAGS:
                    normalized = f"gender={mapped_g}"
                    if normalized not in seen:
                        seen.add(normalized)
                        result.append(normalized)
            elif key.strip().lower() == "pitch" and value.strip().lower() in SUPPORTED_PITCH_TAGS:
                normalized = f"pitch={value.strip().lower()}"
                if normalized not in seen:
                    seen.add(normalized)
                    result.append(normalized)
            continue
        mapped = alias_map.get(candidate.lower().replace("-", ""))
        if mapped and mapped in SUPPORTED_VOICE_TAGS and mapped not in seen:
            seen.add(mapped)
            result.append(mapped)
            continue
        lowered = candidate.lower()
        if lowered in SUPPORTED_PITCH_TAGS and lowered not in seen:
            seen.add(lowered)
            result.append(lowered)
            continue
        for supp_key, supp_values in supported.items():
            match = next((item for item in supp_values if item.lower() == lowered), None)
            if match:
                val = match.lower()
                if val not in seen:
                    seen.add(val)
                    result.append(val)
                break
    return result


def _voice_tag_gender(tags: list[str]) -> str:
    """Return the explicit or legacy gender represented by voice tags."""
    for tag in tags:
        if tag in SUPPORTED_VOICE_TAGS:
            return tag
        if tag.startswith("gender=") and tag.removeprefix("gender=") in SUPPORTED_VOICE_TAGS:
            return tag.removeprefix("gender=")
    return ""


@dataclass(frozen=True)
class _SerializedCharacterHint:
    """Persisted character record or transient StoryState voice/tag hints."""

    name: str
    alias: str = ""
    gender: str = ""
    description: str = ""
    personality: str = ""
    motivation: str = ""
    quirk: str = ""
    voice_tags: list[str] = field(default_factory=list)
    voice_id: str | None = None
    image_reference: str | None = None
    image_reference_path: str | None = None
    image_reference_source: str | None = None
    from_character_record: bool = False


class ImagePathResolver(Protocol):
    """Protocol for resolving image names or aliases to filesystem paths."""

    def resolve_image_path(self, query: str) -> Optional[str]: ...


class ReferenceManager:
    """Own character state and session-scoped character and scene imagery."""

    canvas_manager: Optional[CanvasStateManager] = None

    def __init__(
        self,
        theater: Theater,
        text_response_provider: Optional[TextResponseProvider] = None,
        canvas_manager: Optional[CanvasStateManager] = None,
        image_provider: Optional[ImageProvider] = None,
        speech_provider: Optional[SpeechProvider] = None,
        character_image_style: str = "",
        scene_image_style: str = "",
        decision_provider: Optional[DecisionProvider] = None,
        reference_reconciler: Optional[ReferenceReconciler] = None,
        *,
        story_state: StoryState,
    ) -> None:
        if theater is None:
            raise ValueError("theater is required.")
        self.theater: Theater = theater
        self.reference_generation_enabled: bool = bool(theater.config().get("reference_generation_enabled", True))
        self.text_response_provider: Optional[TextResponseProvider] = text_response_provider
        self.canvas_manager: Optional[CanvasStateManager] = canvas_manager
        if canvas_manager is not None and canvas_manager.notepad is not None:
            self.notepad: Optional[Notepad] = canvas_manager.notepad
        else:
            self.notepad: Optional[Notepad] = None
        self._story_state = story_state
        self.image_provider: Optional[ImageProvider] = image_provider
        self.speech_provider: Optional[SpeechProvider] = speech_provider
        self.character_image_style = str(character_image_style or "").strip()
        self.scene_image_style = scene_image_style.strip()
        self._decision_provider: Optional[DecisionProvider] = decision_provider
        self._reference_reconciler: Optional[ReferenceReconciler] = (
            reference_reconciler
            if reference_reconciler is not None
            else (
                ReferenceReconciler(decision_provider=decision_provider)
                if decision_provider is not None
                else None
            )
        )
        self._scene_descriptions: dict[str, str] = {}
        self._scene_names: dict[str, str] = {}
        self._scene_images_lock = Lock()
        self._reference_updates_lock = Lock()
        self._reference_updates: dict[tuple[str, str], Future[None]] = {}
        self._active_background_jobs: int = 0
        self.max_active_characters = DEFAULT_MAX_ACTIVE_CHARACTERS
        self._characters: dict[str, Character] = {}
        self._characters_lock = Lock()
        self._player_character: Optional[PlayerCharacter] = None
        self._player_character_lock = Lock()
        self._initializing_references = True
        adventure_mode = bool(theater.config().get("story_planning", {}).get("adventure_mode", False))
        character_folders = (
            {} if adventure_mode
            else self._reference_folders(self.theater.characters_dir(), self.characters_dir)
        )
        # Adventure libraries describe possible encounters, not the current cast.
        for folders in character_folders.values():
            name = folders[0].name.replace("_", " ")
            path = self._latest_library_image(folders)
            profile = self._library_profile(folders, "character.yaml")
            if path is None and profile is None:
                continue
            traits = self._read_character_traits(profile.parent) if profile is not None else CharacterTraits()
            self.create_or_update_character(
                name=name, image_reference=str(path) if path is not None else "",
                description=traits.description, personality=traits.personality,
                motivation=traits.motivation, quirk=traits.quirk,
                gender=traits.gender, voice_tags=traits.voice_tags,
            )
        for folders in self._reference_folders(self.theater.scenes_dir(), self.scenes_dir).values():
            name = folders[0].name.replace("_", " ")
            path = self._latest_library_image(folders)
            profile = self._library_profile(folders, "scene.yaml")
            if path is None and profile is None:
                continue
            traits = self._read_scene_traits(profile) if profile is not None else SceneTraits()
            self.create_or_update_scene(
                name=name, description=traits.description,
                image_reference=str(path) if path is not None else None,
            )
        self._initializing_references = False
        self._canvas_captures: dict[str, str] = {}
        self._canvas_captures_lock = Lock()
        self._latest_canvas_capture: Optional[str] = None
        self._load_canvas_captures()
        self._sync_story_state()

    @contextmanager
    def _reference_activity_scope(self) -> Generator[None, None, None]:
        if self._initializing_references:
            yield
            return
        with self._reference_updates_lock:
            self._active_background_jobs += 1
            should_activate = self._active_background_jobs == 1

        if should_activate:
            self._set_canvas_activity(True)

        try:
            yield
        finally:
            with self._reference_updates_lock:
                self._active_background_jobs = max(0, self._active_background_jobs - 1)
                should_deactivate = self._active_background_jobs == 0
            if should_deactivate:
                self._set_canvas_activity(False)

    def _set_canvas_activity(self, active: bool) -> None:
        """Notify connected canvases that background asset generation has started or finished."""
        if self.canvas_manager is not None and self.canvas_manager.tool_response is not None:
            self.canvas_manager.tool_response.set_activity("reference", active=active)

    def submit_reference_update(
        self, kind: Literal["character", "scene"], name: str, update: Callable[[], None],
    ) -> None:
        """Queue an update, preserving submission order for each named reference."""
        key = (kind, self._slug_key(name))
        completion: Future[None] = Future()
        with self._reference_updates_lock:
            previous = self._reference_updates.get(key)
            self._reference_updates[key] = completion
            self._active_background_jobs += 1
            should_activate = self._active_background_jobs == 1

        if should_activate:
            self._set_canvas_activity(True)

        def run() -> None:
            if previous is not None:
                try:
                    previous.result()
                except Exception:
                    pass  # A failed update must not prevent a later retry.
            try:
                update()
            except Exception as exc:
                logger.exception("Background %s update failed for %s", kind, name)
                completion.set_exception(exc)
            else:
                completion.set_result(None)
            finally:
                with self._reference_updates_lock:
                    self._active_background_jobs = max(0, self._active_background_jobs - 1)
                    should_deactivate = self._active_background_jobs == 0
                if should_deactivate:
                    self._set_canvas_activity(False)

        try:
            Thread(target=run, daemon=True).start()
        except Exception as exc:
            with self._reference_updates_lock:
                self._active_background_jobs = max(0, self._active_background_jobs - 1)
                should_deactivate = self._active_background_jobs == 0
            if should_deactivate:
                self._set_canvas_activity(False)
            completion.set_exception(exc)
            raise

    def wait_for_reference_updates(self, names: Sequence[str], timeout: float = 60.0) -> None:
        """Wait for requested updates with one shared deadline; surface failures."""
        deadline = monotonic() + max(0.0, timeout)
        keys = {self._slug_key(name) for name in names}
        with self._reference_updates_lock:
            pending = [
                (kind, name, completion)
                for (kind, name), completion in self._reference_updates.items()
                if name in keys
            ]
        for kind, name, completion in pending:
            try:
                completion.result(timeout=max(0.0, deadline - monotonic()))
            except TimeoutError as exc:
                raise TimeoutError(f"Timed out waiting for {kind} reference '{name}'.") from exc
            except Exception as exc:
                raise RuntimeError(f"Failed to prepare {kind} reference '{name}'.") from exc

    @property
    def characters_dir(self) -> Path | None:
        val = self.theater.updated_characters_dir()
        if val is None or not str(val).strip():
            return None
        return Path(val)

    def _load_canvas_captures(self) -> None:
        """Index existing canvas captures from theater storage."""
        captures_dir = self.theater.canvas_captures_dir()
        if captures_dir.is_dir():
            for capture_file in sorted(captures_dir.iterdir(), key=lambda f: f.stat().st_mtime if f.is_file() else 0.0):
                if capture_file.is_file() and capture_file.suffix.lower() in IMAGE_EXTENSIONS:
                    stem = capture_file.stem
                    path_str = str(capture_file.resolve())
                    self._canvas_captures[stem.casefold()] = path_str
                    self._canvas_captures[self._slug_key(stem)] = path_str
                    self._canvas_captures["canvas_capture"] = path_str
                    self._latest_canvas_capture = stem

    def add_canvas_capture(self, path: str | Path, handle: Optional[str] = None) -> str:
        """Register a canvas capture by path, generating or using the provided handle."""
        p = Path(path)
        if not p.is_file():
            raise ValueError(f"Canvas capture file not found: {path}")
        resolved = str(p.resolve())
        assigned_handle = handle.strip() if handle is not None and handle.strip() else p.stem
        with self._canvas_captures_lock:
            self._canvas_captures[assigned_handle.casefold()] = resolved
            self._canvas_captures[self._slug_key(assigned_handle)] = resolved
            self._canvas_captures["canvas_capture"] = resolved
            self._latest_canvas_capture = assigned_handle
        return assigned_handle

    def save_canvas_capture(self, data: bytes, mime_type: str) -> str | None:
        """Store an immutable canvas snapshot and return its reusable reference tag."""
        extension = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp"}.get(mime_type)
        if not data or extension is None:
            return None
        directory = self.theater.canvas_captures_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"canvas_{hashlib.sha256(data).hexdigest()[:8]}{extension}"
        if not path.exists():
            temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
            try:
                temporary.write_bytes(data)
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
            self.theater.storage_changed()
        return self.add_canvas_capture(path, handle=path.stem)

    def get_canvas_capture_path(self, handle: str) -> Optional[str]:
        """Resolve a canvas capture handle to its file path."""
        if not handle or not str(handle).strip():
            return None
        clean = handle.strip().strip("<>").strip()
        key = self._slug_key(clean)
        with self._canvas_captures_lock:
            if clean.casefold() in self._canvas_captures:
                candidate_path = self._canvas_captures[clean.casefold()]
                if Path(candidate_path).is_file():
                    return candidate_path
            if key in self._canvas_captures:
                candidate_path = self._canvas_captures[key]
                if Path(candidate_path).is_file():
                    return candidate_path
            if key in ("canvas_capture", "canvascapture", "capture") and self._latest_canvas_capture is not None:
                candidate_path = self._canvas_captures.get(self._latest_canvas_capture.casefold())
                if candidate_path is not None and Path(candidate_path).is_file():
                    return candidate_path

        captures_dir = self.theater.canvas_captures_dir()
        if captures_dir.is_dir():
            for ext in IMAGE_EXTENSIONS:
                candidate = captures_dir / f"{clean}{ext}"
                if candidate.is_file():
                    res = str(candidate.resolve())
                    with self._canvas_captures_lock:
                        self._canvas_captures[clean.casefold()] = res
                        self._canvas_captures[key] = res
                    return res
            if key in ("canvas_capture", "canvascapture", "capture"):
                files = [f for f in captures_dir.iterdir() if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS]
                if files:
                    latest = max(files, key=lambda f: f.stat().st_mtime)
                    return str(latest.resolve())
        return None

    def available_canvas_captures(self) -> dict[str, str]:
        """Return registered canvas capture handles and their resolved file paths."""
        with self._canvas_captures_lock:
            return dict(self._canvas_captures)

    @classmethod
    def _reference_folders(cls, authored: Path, updated: Path | None) -> dict[str, list[Path]]:
        """Overlay session folders on authored folders without copying any files."""
        folders: dict[str, list[Path]] = {}
        for root in (authored, updated):
            if root is None or not root.is_dir():
                continue
            for directory in sorted(root.iterdir()):
                if directory.is_dir() and directory.resolve().is_relative_to(root.resolve()):
                    folders.setdefault(cls._slug_key(directory.name), []).insert(0, directory)
        return folders

    @staticmethod
    def _latest_library_image(folders: list[Path]) -> Path | None:
        for directory in folders:
            image = get_latest_iteration_file(directory)
            if image is not None and image.resolve().is_relative_to(directory.resolve()):
                return image
        return None

    @staticmethod
    def _library_profile(folders: list[Path], filename: str) -> Path | None:
        for directory in folders:
            profile = directory / filename
            if profile.is_file() and profile.resolve().is_relative_to(directory.resolve()):
                return profile
        return None

    @classmethod
    def _library_images(cls, authored: Path, updated: Path | None) -> dict[str, str]:
        images: dict[str, str] = {}
        for folders in cls._reference_folders(authored, updated).values():
            image = cls._latest_library_image(folders)
            if image is not None:
                images[folders[0].name.replace("_", " ")] = str(image)
        return images

    @staticmethod
    def _next_library_iteration(directory: Path, previous: Path | None) -> int:
        previous_number = parse_iteration_number(previous.name) if previous is not None else None
        return max(get_next_iteration_number(directory), (previous_number or 0) + 1)

    @staticmethod
    def _read_scene_traits(profile: Path) -> SceneTraits:
        try:
            return SceneTraits.model_validate(yaml.safe_load(profile.read_text(encoding="utf-8")))
        except (OSError, ValueError, yaml.YAMLError) as exc:
            logger.warning("[ReferenceManager] Could not read scene traits from %s: %s", profile, exc)
        return SceneTraits()

    def _save_scene_traits(self, name: str) -> None:
        if self._initializing_references:
            return
        key = self._slug_key(name)
        if key not in self._scene_descriptions:
            return
        directory = self._scene_reference_dir(name)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "scene.yaml").write_text(
                yaml.safe_dump({"description": self._scene_descriptions[key]}, sort_keys=False, allow_unicode=True),
                encoding="utf-8",
            )
            self.theater.storage_changed()
        except OSError as exc:
            logger.warning("[ReferenceManager] Could not save scene traits for %s: %s", name, exc)

    @staticmethod
    def _read_character_traits(directory: Path) -> CharacterTraits:
        profile = directory / "character.yaml"
        if profile.is_file():
            try:
                data = yaml.safe_load(profile.read_text(encoding="utf-8"))
                if type(data) is dict:
                    return CharacterTraits.model_validate(data)
            except (OSError, ValueError, yaml.YAMLError) as exc:
                logger.warning("[ReferenceManager] Could not read character traits from %s: %s", profile, exc)
        return CharacterTraits()

    def _save_character_traits(self, character: Character) -> None:
        if self._initializing_references:
            return
        directory = self._character_reference_dir(character.name)
        if directory is None:
            return
        traits = CharacterTraits(
            description=character.description, personality=character.personality,
            motivation=character.motivation, quirk=character.quirk,
            gender=character.gender, voice_tags=character.voice_tags,
        )
        try:
            directory.mkdir(parents=True, exist_ok=True)
            (directory / "character.yaml").write_text(
                yaml.safe_dump(traits.model_dump(), sort_keys=False, allow_unicode=True), encoding="utf-8",
            )
            self.theater.storage_changed()
        except OSError as exc:
            logger.warning("[ReferenceManager] Could not save character traits for %s: %s", character.name, exc)

    @property
    def scenes_dir(self) -> Path:
        """Writable session scene library; authored images remain in the theater."""
        return self.theater.updated_scenes_dir()

    def _scene_reference_dir(self, name: str) -> Path:
        key = self._slug_key(name)
        root = self.scenes_dir
        if root.is_dir():
            for directory in sorted(root.iterdir()):
                if directory.is_dir() and self._slug_key(directory.name) == key:
                    return directory
        directory = root / get_character_folder_name(name)
        abs_dir = Path(os.path.abspath(directory))
        abs_root = Path(os.path.abspath(root))
        if not abs_dir.is_relative_to(abs_root) or abs_dir == abs_root:
            raise ValueError("Scene name must identify a folder inside the scene library.")
        return directory

    def list_references(self, include_characters: bool = True) -> list[dict[str, str]]:
        """Catalog authored assets, named references, and registered canvas captures."""
        entries: list[dict[str, str]] = []
        root = self.theater.references_dir()
        config = self.theater.config()
        cover_stem = Path(config.get("starting_image", "")).stem
        exclude_cover = config.get("image_generation", {}).get("exclude_starter", True)
        for image in sorted(root.rglob("*")):
            if not image.is_file() or image.suffix.lower() not in IMAGE_EXTENSIONS:
                continue
            if image.is_relative_to(root / "characters") or image.is_relative_to(root / "scenes"):
                continue
            if exclude_cover and image.stem == cover_stem:
                continue
            name = image.stem if image.parent == root else f"{image.parent.name}_{image.stem}"
            entries.append({
                "name": name,
                "alias": re.sub(r"[^a-zA-Z0-9_-]", "_", name),
                "path": str(image),
                "title": extract_image_metadata_title(str(image)) or "",
                "description": extract_image_metadata_description(str(image)) or f"Image {name}",
            })
        named_images = [("Scene", self.available_scene_images())]
        if include_characters:
            named_images.insert(0, ("Character", self.available_character_images()))
        for kind, images in named_images:
            for name, path in images.items():
                entries.append({
                    "name": name,
                    "alias": f"<{name}>",
                    "path": path,
                    "title": extract_image_metadata_title(path) or f"Reference: {name}",
                    "description": extract_image_metadata_description(path) or (
                        f"{kind} reference; use the exact name tag in image and animation prompts."
                    ),
                })
        seen_capture_paths: set[str] = set()
        for handle, path in self.available_canvas_captures().items():
            if handle == "canvas_capture" or path in seen_capture_paths or not Path(path).is_file():
                continue
            seen_capture_paths.add(path)
            entries.append({
                "name": handle,
                "alias": f"<{handle}>",
                "path": path,
                "title": f"Canvas capture: {handle}",
                "description": "Saved canvas capture; use the exact tag in image and animation prompts.",
            })
        return entries

    def recent_reference_tags(self, limit: int = 10) -> list[str]:
        """Return path-free tool catalog tags, newest image modification first."""
        dated_tags: list[tuple[int, str]] = []
        for entry in self.list_references():
            try:
                modified = Path(entry["path"]).stat().st_mtime_ns
            except OSError:
                # A reference can disappear while the canvas update is assembled.
                continue
            dated_tags.append((modified, entry["alias"]))
        dated_tags.sort(key=lambda item: item[0], reverse=True)
        return [tag for _, tag in dated_tags[:max(0, limit)]]

    def find_image_names(self, query: str = "", include_characters: bool = True) -> list[dict[str, str]]:
        """Search only reference names, tags, and metadata."""
        entries = self.list_references(include_characters=include_characters)
        clean_query = query.strip().casefold()
        if not clean_query:
            return entries
        return [entry for entry in entries if any(
            clean_query in entry[field].casefold()
            for field in ("name", "alias", "title", "description")
        )]

    def available_scene_images(self) -> dict[str, str]:
        """List latest session images with authored images as the fallback."""
        return self._library_images(self.theater.scenes_dir(), self.scenes_dir)

    def get_scene_visual_path(self, name: str) -> str | None:
        """Resolve an exact scene name or canonical slug, without partial matching."""
        key = self._slug_key(name)
        if not key:
            return None
        for available_name, path in self.available_scene_images().items():
            if key == self._slug_key(available_name):
                return path
        return None

    def get_latest_reference_path_for_scene(self, query: str) -> str | None:
        """Resolve a scene name, folder path, or iteration path to its latest image."""
        clean = query.strip()
        if not clean:
            return None
        path = self.get_scene_visual_path(clean)
        if path is not None:
            return path
        requested = Path(clean)
        name = requested.parent.name if requested.suffix.lower() in IMAGE_EXTENSIONS else requested.name
        return self.get_scene_visual_path(name)

    def _scene_image_entry(self, name: str, image: Path) -> dict[str, str]:
        alias = f"output/artifacts/updated_references/scenes/{image.parent.name}/{image.name}"
        if image.resolve().is_relative_to(self.theater.scenes_dir().resolve()):
            alias = f"references/scenes/{image.relative_to(self.theater.scenes_dir()).as_posix()}"
        return {
            "name": f"{image.parent.name}_{image.stem}",
            "alias": alias,
            "path": str(image),
            "title": f"Reference: {name}",
            "description": f"Scene reference for {name}.",
        }

    def _should_regenerate_reference_image(
        self,
        *,
        kind: Literal["character", "scene"],
        name: str,
        previous_description: str,
        new_description: str,
        has_existing_image: bool,
    ) -> bool:
        """Decide whether a description change warrants generating a new reference image."""
        if self._initializing_references:
            return False
        if not self.reference_generation_enabled or self.image_provider is None:
            return False
        if not has_existing_image:
            return False
        prev_clean = previous_description.strip()
        new_clean = new_description.strip()
        if not prev_clean or not new_clean or prev_clean == new_clean:
            return False
        if self._decision_provider is None:
            return True

        if kind == "character":
            question_name = "regenerate_character_reference"
            instructions = (
                "Determine whether the change from the previous character description to the new "
                "character description requires generating a brand-new reference portrait image. "
                "Be strict and conservative: return true ONLY for a major, lasting, unmistakable "
                "change to the character's core visual appearance that makes the existing portrait "
                "materially inaccurate (such as a complete wardrobe/outfit change, prominent "
                "permanent scarring or physical transformation, significant aging, species/form "
                "change, or a drastic hair/appearance overhaul). "
                "Return false for rewording, elaboration, or summaries compatible with the "
                "previous look; temporary facial expressions, emotions, poses, or actions; held "
                "items or transient props; minor superficial details (dirt, light scuffs, small "
                "accessories); or non-visual traits (personality, backstory, role, mood, status)."
            )
        else:
            question_name = "regenerate_scene_reference"
            instructions = (
                "Determine whether the change from the previous scene description to the new "
                "scene description requires generating a brand-new scene reference image. "
                "Be strict and conservative: return true ONLY for a major, lasting, unmistakable "
                "physical transformation of the location or architecture that makes the existing "
                "scene reference materially inaccurate (such as destruction, collapse, fire/ruin, "
                "flooding, major structural remodeling, or a fundamental biome/environment shift). "
                "Return false for rewording, elaboration, or added background details compatible "
                "with the existing location; temporary time-of-day, lighting, or light weather "
                "changes; transient events, arriving/departing characters, crowds, or movable "
                "props; or non-visual lore, mood, and narrative context."
            )

        input_text = (
            f"Reference Type: {kind}\n"
            f"Reference Name: {name}\n"
            f"Previous Description:\n{prev_clean}\n\n"
            f"New Description:\n{new_clean}"
        )
        decision = self._decision_provider.decide(
            DecisionRequest(
                input_text=input_text,
                questions=(
                    PredicateQuestion(
                        name=question_name,
                        instructions=instructions,
                    ),
                ),
            )
        )
        answer = decision.get_predicate(question_name)
        should_regenerate = answer.passed(REFERENCE_IMAGE_REGENERATION_THRESHOLD)
        logger.debug(
            "[ReferenceManager] Regeneration decision for %s '%s': probability=%.3f threshold=%.2f -> %s",
            kind,
            name,
            answer.probability,
            REFERENCE_IMAGE_REGENERATION_THRESHOLD,
            should_regenerate,
        )
        return should_regenerate

    def create_or_update_scene(
        self, name: str, description: str = "", image_reference: str | None = None,
    ) -> dict[str, str] | None:
        """Bind or generate scene imagery and return its session reference entry.

        Existing images are reused on first binding. A changed nonempty description
        generates a new iteration using the previous image for visual continuity
        only when the decision provider (if configured) approves it as a major visual
        change. An explicit image reference imports an image into the session library.
        Generation failures preserve the previous image.
        With reference generation disabled, records without imagery return only
        their name and description.
        """
        name = name.strip()
        if not self._slug_key(name):
            raise ValueError("Scene name cannot be empty.")
        with self._reference_activity_scope():
            if not self._initializing_references:
                name = self._reconcile_scene_name(name, context=description)
            with self._scene_images_lock:
                directory = self._scene_reference_dir(name)
                existing_path = self.get_scene_visual_path(name)
                previous = Path(existing_path) if existing_path is not None else None
                key = self._slug_key(name)
                self._scene_names.setdefault(key, name)
                clean_description = description.strip()
                if image_reference:
                    resolved = self.get_latest_reference_path_for_scene(image_reference)
                    source = Path(resolved or image_reference)
                    if not source.is_file():
                        source = self.theater.directory() / image_reference
                    if not source.is_file() or source.suffix.lower() not in IMAGE_EXTENSIONS:
                        raise ValueError("Scene image reference must identify a supported image file.")
                    authored_root = self.theater.scenes_dir().resolve()
                    if source.resolve().is_relative_to(authored_root):
                        previous = source
                    elif source.parent.resolve() != directory.resolve():
                        directory.mkdir(parents=True, exist_ok=True)
                        destination = directory / f"{get_next_iteration_number(directory)}{source.suffix.lower()}"
                        shutil.copy2(source, destination)
                    if not source.resolve().is_relative_to(authored_root):
                        previous = get_latest_iteration_file(directory)
                elif self.reference_generation_enabled:
                    should_generate = previous is None
                    if (
                        not should_generate
                        and clean_description
                        and key in self._scene_descriptions
                        and self._scene_descriptions[key]
                        and clean_description != self._scene_descriptions[key]
                    ):
                        should_generate = self._should_regenerate_reference_image(
                            kind="scene",
                            name=name,
                            previous_description=self._scene_descriptions[key],
                            new_description=clean_description,
                            has_existing_image=True,
                        )
                    if should_generate:
                        generated = self._generate_scene_reference(name, clean_description, directory, previous)
                        if generated is not None:
                            previous = generated
                        elif previous is not None or not self._initializing_references:
                            return self._scene_image_entry(name, previous) if previous is not None else None
                if clean_description or (not self.reference_generation_enabled and key not in self._scene_descriptions):
                    self._scene_descriptions[key] = clean_description
                self._save_scene_traits(name)
                if not self._initializing_references and self.canvas_manager is not None:
                    self.canvas_manager.notify_scenes_updated()
                if previous is None and not self.reference_generation_enabled:
                    return {"name": name, "description": self._scene_descriptions[key]}
                return self._scene_image_entry(name, previous) if previous is not None else None

    def _generate_scene_reference(
        self, name: str, description: str, directory: Path, previous: Path | None,
    ) -> Path | None:
        if not self.reference_generation_enabled or self.image_provider is None:
            return None
        prompt = (
            f"Scene reference image of {name}. "
            f"Environment: {description or 'distinctive adventure location'}. "
            "Wide establishing view, consistent landmarks and spatial layout, no text, no collage."
        )
        if self.scene_image_style:
            prompt += f" Style: {self.scene_image_style}."
        try:
            references: list[ImageReference] = []
            if previous is not None:
                suffix = previous.suffix.lower()
                mime = "image/png" if suffix == ".png" else "image/webp" if suffix == ".webp" else "image/jpeg"
                references.append(
                    ImageReference(
                        name=previous.name,
                        data=previous.read_bytes(),
                        mime_type=mime,
                        label=name,
                        kind="scene",
                    )
                )
            result = self.image_provider.generate(ImageGenerationRequest(
                prompt=prompt, references=references, aspect_ratio="16:9",
            ))
            image = Image.open(BytesIO(result.image_bytes)).convert("RGB")
            directory.mkdir(parents=True, exist_ok=True)
            iteration = self._next_library_iteration(directory, previous)
            ext = ".webp" if result.mime_type == "image/webp" else ".jpg" if result.mime_type in ("image/jpeg", "image/jpg") else ".png"
            output = directory / f"{iteration}{ext}"
            exif = image.getexif()
            embed_image_metadata(exif, f"Scene reference for {name} (iteration {iteration}). {prompt}")
            image.save(output, "PNG" if ext == ".png" else "WEBP" if ext == ".webp" else "JPEG", exif=exif, quality=95)
            self.theater.storage_changed()
            return output
        except (ImageProviderError, OSError, ValueError) as exc:
            logger.warning("[ReferenceManager] Could not create scene image for %s: %s", name, exc)
        except Exception:
            logger.exception("[ReferenceManager] Unexpected scene image failure for %s", name)
        return None

    def available_character_images(self) -> dict[str, str]:
        """List named session portraits, including characters outside the active scene."""
        images = self._library_images(self.theater.characters_dir(), self.characters_dir)
        player = self.get_player_character()
        if player is not None and player.reference_path and Path(player.reference_path).is_file():
            images[player.name or "Player"] = self.get_latest_reference_path_for_character(player.name or "player") or player.reference_path
        return images

    def get_character_visual_path(self, name: str) -> str | None:
        """Resolve an explicit prompt tag by exact name or alias, never a partial name."""
        key = self._slug_key(name)
        if not key:
            return None
        character = self._existing_character(name)
        if character is not None:
            return self.get_latest_reference_path_for_character(character.name)
        player = self.get_player_character()
        if player is not None and key in {self._slug_key(player.name), "player"}:
            return self.get_latest_reference_path_for_character(player.name or "player")
        for available_name, path in self.available_character_images().items():
            if key == self._slug_key(available_name):
                return path
        return None

    @property
    def references_dir(self) -> Path | None:
        val = self.theater.references_dir()
        if val is None or not str(val).strip():
            return None
        return Path(val)

    def _parse_initial_characters(self, raw: object) -> list[Character]:
        if not raw:
            return []
        try:
            items = raw.items()  # type: ignore[union-attr]
            char_list = [{"name": name, **val} for name, val in items]
        except (AttributeError, TypeError):
            try:
                char_list = list(raw)  # type: ignore[arg-type]
            except TypeError:
                char_list = []

        characters: list[Character] = []
        for item in char_list:
            try:
                try:
                    if not item.get("gender"):
                        clean_tags = normalize_voice_tags(item.get("voice_tags", item.get("voice_type")))
                        item["gender"] = _voice_tag_gender(clean_tags) or "female"
                except (AttributeError, TypeError):
                    pass
                characters.append(Character.model_validate(item))
            except Exception as exc:
                logger.warning("[ReferenceManager] Skipping invalid initial character: %s (%s)", item, exc)
        return characters

    @property
    def story_state(self) -> StoryState:
        return self._story_state

    @story_state.setter
    def story_state(self, value: StoryState) -> None:
        if value is None:
            raise ValueError("story_state cannot be None.")
        self._story_state = value
        self._sync_story_state()

    @property
    def decision_provider(self) -> Optional[DecisionProvider]:
        return self._decision_provider

    @property
    def reference_reconciler(self) -> Optional[ReferenceReconciler]:
        return self._reference_reconciler

    def _existing_character_candidates(self) -> list[ReferenceCandidate]:
        candidates: list[ReferenceCandidate] = []
        seen_slugs: set[str] = set()
        with self._characters_lock:
            characters = list(self._characters.values())
        for char in characters:
            slug = self._slug_key(char.name)
            if not slug or slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            candidates.append(
                ReferenceCandidate(
                    name=char.name,
                    kind="character",
                    description=char.description or char.personality,
                )
            )
        for slug, folders in self._reference_folders(
            self.theater.characters_dir(), self.characters_dir,
        ).items():
            if slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            display_name = folders[0].name.replace("_", " ").strip()
            if not display_name:
                continue
            profile = self._library_profile(folders, "character.yaml")
            traits = self._read_character_traits(profile.parent) if profile is not None else CharacterTraits()
            candidates.append(
                ReferenceCandidate(
                    name=display_name,
                    kind="character",
                    description=traits.description or traits.personality,
                )
            )
        return candidates

    def _existing_scene_candidates(self) -> list[ReferenceCandidate]:
        candidates: list[ReferenceCandidate] = []
        seen_slugs: set[str] = set()
        with self._scene_images_lock:
            scene_descriptions = dict(self._scene_descriptions)
            scene_names = dict(self._scene_names)
        for slug, folders in self._reference_folders(
            self.theater.scenes_dir(), self.scenes_dir,
        ).items():
            if slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            display_name = scene_names.get(slug) or folders[0].name.replace("_", " ").strip()
            if not display_name:
                continue
            desc = scene_descriptions.get(slug, "")
            if not desc:
                profile = self._library_profile(folders, "scene.yaml")
                if profile is not None:
                    desc = self._read_scene_traits(profile).description
            candidates.append(
                ReferenceCandidate(
                    name=display_name,
                    kind="scene",
                    description=desc,
                )
            )
        for slug, desc in scene_descriptions.items():
            if slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            display_name = scene_names.get(slug) or slug.replace("_", " ").strip()
            if not display_name:
                continue
            candidates.append(
                ReferenceCandidate(
                    name=display_name,
                    kind="scene",
                    description=desc,
                )
            )
        return candidates

    def _reconcile_character_name(self, name: str, context: str = "") -> str:
        if self._reference_reconciler is None:
            return name
        candidates = self._existing_character_candidates()
        if not candidates:
            return name
        result = self._reference_reconciler.reconcile(
            name,
            candidates,
            kind="character",
            context=context,
        )
        if result.reconciled:
            logger.debug(
                "[ReferenceManager] Reconciled character '%s' -> '%s'",
                name,
                result.resolved_name,
            )
            return result.resolved_name
        return name

    def _reconcile_scene_name(self, name: str, context: str = "") -> str:
        if self._reference_reconciler is None:
            return name
        candidates = self._existing_scene_candidates()
        if not candidates:
            return name
        result = self._reference_reconciler.reconcile(
            name,
            candidates,
            kind="scene",
            context=context,
        )
        if result.reconciled:
            logger.debug(
                "[ReferenceManager] Reconciled scene '%s' -> '%s'",
                name,
                result.resolved_name,
            )
            return result.resolved_name
        return name

    def reconcile_prompt_references(
        self,
        prompt: str,
        visual: Optional[ImagePathResolver] = None,
    ) -> tuple[str, dict[str, str]]:
        """Reconcile bracketed <...> reference tags in a prompt against existing references.

        Returns the prompt with reconciled canonical tags and a mapping of original tag
        names to their reconciled canonical names.
        """
        if not prompt or self._reference_reconciler is None:
            return prompt, {}
        raw_tags = re.findall(r"<([^<>]+)>", prompt)
        tags = list(dict.fromkeys(tag.strip() for tag in raw_tags if tag.strip()))
        if not tags:
            return prompt, {}

        unmatched_tags: list[str] = []
        for tag in tags:
            tag_cf = tag.casefold()
            if tag_cf.startswith("canvas_capture") or tag_cf in ("capture", "canvascapture"):
                continue
            if self.get_character_visual_path(tag) is not None:
                continue
            if self.get_scene_visual_path(tag) is not None:
                continue
            if self.get_canvas_capture_path(tag) is not None:
                continue
            if visual is not None and visual.resolve_image_path(tag) is not None:
                continue
            unmatched_tags.append(tag)

        if not unmatched_tags:
            return prompt, {}

        candidates = self._existing_character_candidates() + self._existing_scene_candidates()
        if not candidates:
            return prompt, {}

        results = self._reference_reconciler.reconcile_many(
            unmatched_tags,
            candidates,
            context=prompt,
        )
        mapping: dict[str, str] = {
            tag: res.resolved_name
            for tag, res in results.items()
            if res.reconciled and res.resolved_name != tag
        }
        if not mapping:
            return prompt, {}

        def _replace_tag(match: re.Match[str]) -> str:
            inner = match.group(1).strip()
            replacement = mapping.get(inner)
            if replacement is not None:
                return f"<{replacement}>"
            return match.group(0)

        rewritten = re.sub(r"<([^<>]+)>", _replace_tag, prompt)
        return rewritten, mapping

    def _sync_story_state(self) -> None:
        if self._initializing_references:
            return

        pc = self.get_player_character()
        pc_state: Optional[PlayerCharacterState] = None
        if pc is not None:
            pc_state = PlayerCharacterState(
                name=pc.name,
                image_description=pc.image_description,
                reference=pc.reference,
            )

        chars = self.get_present_characters()
        chars_state: dict[str, CharacterState] = {
            c.name: CharacterState(
                name=c.name,
                personality=c.personality,
                motivation=c.motivation,
                quirk=c.quirk,
                image_reference=c.image_reference,
            )
            for c in chars
        }

        refs = self.get_character_references()

        self._story_state.set_player_character(pc_state)
        self._story_state.set_characters(chars_state)
        self._story_state.set_character_references(refs)

    @staticmethod
    def _character_key(name: str) -> str:
        return re.sub(r"\s+", " ", str(name or "").strip()).casefold()

    @staticmethod
    def _slug_key(name: str) -> str:
        return re.sub(r"[^a-zA-Z0-9]+", "_", str(name or "").strip().lower()).strip("_")

    @staticmethod
    def _alias_for_name(name: str) -> str:
        alias = re.sub(r"[^a-zA-Z0-9]+", "_", str(name or "").strip().lower()).strip("_")
        if not alias:
            raise ValueError("Character alias cannot be empty.")
        return alias

    def _existing_character(self, name_or_alias: str) -> Character | None:
        key = self._character_key(name_or_alias)
        slug = self._slug_key(name_or_alias)
        with self._characters_lock:
            character = self._characters.get(str(name_or_alias))
            if character is not None:
                return character
            return next((
                character for alias, character in self._characters.items()
                if self._character_key(alias) == key
                or self._character_key(character.name) == key
                or (slug and (self._slug_key(alias) == slug or self._slug_key(character.name) == slug))
            ), None)

    def _serialized_character(self, name_or_alias: str) -> _SerializedCharacterHint | None:
        key = self._character_key(name_or_alias)
        slug = self._slug_key(name_or_alias)
        story_state = self.story_state

        # Check characters in story planning state
        planning = story_state.get_story_planning_state()
        raw_characters = planning.get("characters", [])

        for item in (raw_characters or ()):
            try:
                character = Character.model_validate(item)
                if (
                    self._character_key(character.name) == key
                    or (character.alias and self._character_key(character.alias) == key)
                    or (slug and (self._slug_key(character.name) == slug or (character.alias and self._slug_key(character.alias) == slug)))
                ):
                    return _SerializedCharacterHint(
                        name=character.name,
                        alias=character.alias,
                        gender=character.gender,
                        description=character.description,
                        personality=character.personality,
                        motivation=character.motivation,
                        quirk=character.quirk,
                        voice_tags=list(character.voice_tags),
                        voice_id=character.voice_id,
                        image_reference=character.image_reference,
                        image_reference_path=character.image_reference_path,
                        image_reference_source=character.image_reference_source,
                        from_character_record=True,
                    )
            except Exception:
                continue

        # Check canvas story_state._character
        raw_char = story_state._character(name_or_alias)
        if raw_char is not None:
            try:
                character = Character.model_validate(raw_char)
                return _SerializedCharacterHint(
                    name=character.name,
                    alias=character.alias,
                    gender=character.gender,
                    description=character.description,
                    personality=character.personality,
                    motivation=character.motivation,
                    quirk=character.quirk,
                    voice_tags=list(character.voice_tags),
                    voice_id=character.voice_id,
                    image_reference=character.image_reference,
                    image_reference_path=character.image_reference_path,
                    image_reference_source=character.image_reference_source,
                    from_character_record=True,
                )
            except Exception:
                pass

        tags_res = story_state.get_character_voice_tags(name_or_alias)
        voice_tags = [str(t) for t in tags_res]
        tag_gender = _voice_tag_gender(voice_tags)

        voice_res = story_state.get_character_voice(name_or_alias)
        voice_id = str(voice_res).strip() if voice_res and str(voice_res).strip() else None

        desc_res = story_state.get_character_description(name_or_alias)
        description = desc_res.strip() if desc_res and desc_res.strip().lower() != key else ""

        if voice_tags or voice_id or description:
            return _SerializedCharacterHint(
                name=name_or_alias,
                gender=tag_gender,
                description=description,
                voice_tags=voice_tags,
                voice_id=voice_id,
                from_character_record=False,
            )

        return None

    def _characters_base_dir(self) -> Path | None:
        chars_dir = self.characters_dir
        if chars_dir is not None:
            return chars_dir
        return None

    def _character_reference_dir(self, name: str) -> Path | None:
        base_dir = self._characters_base_dir()
        if base_dir is None:
            return None
        key = self._slug_key(name)
        if base_dir.is_dir():
            for directory in sorted(base_dir.iterdir()):
                if directory.is_dir() and self._slug_key(directory.name) == key:
                    return directory
        return base_dir / get_character_folder_name(name)

    def get_latest_reference_path_for_character(self, query: str) -> str | None:
        """Return the filesystem path to the latest iteration reference for query."""
        clean = str(query or "").strip()
        if not clean:
            return None

        # 1. Check existing character in memory by name/alias
        char = self._existing_character(clean)
        if char is not None:
            char_dir = self._character_reference_dir(char.name)
            if char_dir is not None and char_dir.is_dir():
                latest = get_latest_iteration_file(char_dir)
                if latest is not None and latest.is_file():
                    return str(latest)
            if char.image_reference_path and Path(char.image_reference_path).is_file():
                return char.image_reference_path

        player = self.get_player_character()
        if player is not None:
            p_name = (player.name or "").strip()
            p_ref = (player.reference or "").strip()
            p_ref_path = (player.reference_path or "").strip()
            if (
                clean.casefold() in (p_name.casefold(), p_ref.casefold(), p_ref_path.casefold(), "player")
                or (p_name and self._character_key(p_name) == self._character_key(clean))
            ):
                p_dir = self._character_reference_dir(p_name or "player")
                if p_dir is not None and p_dir.is_dir():
                    latest = get_latest_iteration_file(p_dir)
                    if latest is not None and latest.is_file():
                        return str(latest)
                if player.reference_path and Path(player.reference_path).is_file():
                    return player.reference_path

        # 2. Resolve names and iteration aliases within the session character library.
        base_dir = self._characters_base_dir()
        req_path = Path(clean)
        candidates = [req_path.stem, req_path.name]
        if req_path.parent.name and req_path.parent.name not in (".", ""):
            candidates.append(req_path.parent.name)

        for cand in candidates:
            cand_clean = cand.strip()
            if not cand_clean or cand_clean.lower() in ("references", "images", "artifacts", "output", "characters"):
                continue

            matched_char = self._existing_character(cand_clean)
            if matched_char is not None:
                matched_dir = self._character_reference_dir(matched_char.name)
                if matched_dir is not None and matched_dir.is_dir():
                    latest = get_latest_iteration_file(matched_dir)
                    if latest is not None and latest.is_file():
                        return str(latest)
                if matched_char.image_reference_path and Path(matched_char.image_reference_path).is_file():
                    return matched_char.image_reference_path

            if player is not None:
                p_name = (player.name or "").strip()
                if cand_clean.casefold() in (p_name.casefold(), "player") or (
                    p_name and self._character_key(p_name) == self._character_key(cand_clean)
                ):
                    p_dir = self._character_reference_dir(p_name or "player")
                    if p_dir is not None and p_dir.is_dir():
                        latest = get_latest_iteration_file(p_dir)
                        if latest is not None and latest.is_file():
                            return str(latest)
                    if player.reference_path and Path(player.reference_path).is_file():
                        return player.reference_path

            if base_dir is not None and base_dir.is_dir():
                cand_dir = self._character_reference_dir(cand_clean)
                if cand_dir is not None and cand_dir.is_dir():
                    latest = get_latest_iteration_file(cand_dir)
                    if latest is not None and latest.is_file():
                        return str(latest)

        for candidate in candidates:
            for name, path in self._library_images(self.theater.characters_dir(), self.characters_dir).items():
                if self._slug_key(candidate) == self._slug_key(name):
                    return path
        return None

    def _reference_entry(self, reference: str | None) -> dict[str, str] | None:
        """Resolve a reference by an exact stable identifier or canonical slug.

        Fuzzy matching is intentionally prohibited here: choosing a wrong
        portrait is worse than creating a new one for character cohesion.
        Matches:
        1. Character iteration folder latest iteration.
        2. Exact path, filename, name, alias, or stem.
        3. Normalized slug matching (e.g. 'Lady Lux' <-> 'lady_lux.jpg').
        4. Fallback match to an already-generated character portrait ({slug}_character).
        """
        if not reference:
            return None
        requested = str(reference).strip()
        if not requested:
            return None

        # Resolve the latest session iteration first.
        char_dir = self._character_reference_dir(requested)
        if char_dir is not None and char_dir.is_dir():
            latest = get_latest_iteration_file(char_dir)
            if latest is not None and latest.is_file():
                alias = f"output/artifacts/updated_references/characters/{char_dir.name}/{latest.name}"
                return {
                    "name": f"{char_dir.name}_{latest.stem}",
                    "alias": alias,
                    "path": str(latest),
                    "title": f"Reference: {requested}",
                    "description": f"Character reference for {requested}.",
                }

        for name, path in self._library_images(self.theater.characters_dir(), self.characters_dir).items():
            if self._slug_key(requested) == self._slug_key(name):
                return {"name": name, **self._session_reference_entry(name, Path(path))}

        # Check if requested is an exact file path that exists
        req_p = Path(requested)
        if req_p.is_file():
            if req_p.parent.resolve() == self.theater.characters_dir().resolve():
                return None
            alias = req_p.stem
            return {
                "name": req_p.stem,
                "alias": alias,
                "path": str(req_p),
                "title": req_p.stem,
                "description": f"Reference image {req_p.name}",
            }

        ref_dir = self.references_dir
        if ref_dir is None or not os.path.isdir(ref_dir):
            return None

        entries: list[dict[str, str]] = []
        for root, _, files in os.walk(ref_dir):
            for filename in files:
                p_file = Path(filename)
                if p_file.suffix.lower() in IMAGE_EXTENSIONS:
                    full_p = os.path.join(root, filename)
                    p_obj = Path(full_p)
                    entries.append({
                        "name": p_obj.stem,
                        "alias": p_obj.stem,
                        "path": full_p,
                        "title": p_obj.stem,
                        "description": f"Reference image {filename}",
                    })

        normalized = self._character_key(requested)
        req_path_obj = Path(requested)
        filename = self._character_key(req_path_obj.name)
        stem = self._character_key(req_path_obj.stem)
        norm_req_path = os.path.normcase(os.path.normpath(requested))

        # Pass 1: Exact matches (path, filename, stem, name, alias, character_key)
        for entry in entries:
            entry_path = entry.get("path", "")
            entry_name = entry.get("name", "")
            entry_alias = entry.get("alias", "")
            entry_filename = Path(entry_path).name
            entry_stem = Path(entry_path).stem

            if entry_path and os.path.normcase(os.path.normpath(entry_path)) == norm_req_path:
                return entry

            values = (entry_path, entry_name, entry_alias)
            if any(self._character_key(value) == normalized for value in values):
                return entry

            if self._character_key(entry_filename) == filename:
                return entry

            if entry_stem and (
                self._character_key(entry_stem) == stem
                or self._character_key(entry_stem) == normalized
            ):
                return entry

        # Pass 2: Normalized slug identifier match (e.g., 'Lady Lux' <-> 'lady_lux.jpg')
        req_slug = self._slug_key(req_path_obj.stem) or self._slug_key(requested)
        if req_slug:
            for entry in entries:
                entry_path = entry.get("path", "")
                entry_stem = Path(entry_path).stem if entry_path else ""
                entry_slugs = {
                    self._slug_key(entry_stem),
                    self._slug_key(entry.get("alias", "")),
                    self._slug_key(entry.get("name", "")),
                }
                entry_slugs.discard("")
                if req_slug in entry_slugs:
                    return entry

            # Pass 3: Fallback match to an already-generated character portrait
            generated_char_slug = f"{req_slug}_character"
            for entry in entries:
                entry_path = entry.get("path", "")
                entry_stem = Path(entry_path).stem if entry_path else ""
                entry_slugs = {
                    self._slug_key(entry_stem),
                    self._slug_key(entry.get("alias", "")),
                    self._slug_key(entry.get("name", "")),
                }
                entry_slugs.discard("")
                if generated_char_slug in entry_slugs:
                    return entry

        return None

    def _generate_character_reference(
        self,
        character: Character,
        previous_reference_path: str | None = None,
    ) -> dict[str, str] | None:
        if not self.reference_generation_enabled or self.image_provider is None:
            return None

        char_dir = self._character_reference_dir(character.name)
        if char_dir is None:
            return None

        prev_file: Path | None = None
        if previous_reference_path and Path(previous_reference_path).is_file():
            prev_file = Path(previous_reference_path)
        else:
            prev_file = get_latest_iteration_file(char_dir)

        request_references: list[ImageReference] = []
        if prev_file is not None and prev_file.is_file():
            try:
                prev_data = prev_file.read_bytes()
                prev_suffix = prev_file.suffix.lower()
                prev_mime = "image/png" if prev_suffix == ".png" else "image/webp" if prev_suffix == ".webp" else "image/jpeg"
                request_references.append(
                    ImageReference(
                        name=prev_file.name,
                        data=prev_data,
                        mime_type=prev_mime,
                        label=character.name,
                        kind="character",
                    )
                )
            except OSError as exc:
                logger.warning("[ReferenceManager] Could not read previous reference %s: %s", prev_file, exc)

        prompt = (
            f"Single-character reference portrait of {character.name}. "
            f"Appearance: {character.description or character.personality or 'distinctive adventure character'}. "
            "Square head-and-shoulders portrait, clear face and silhouette, neutral background, "
            "consistent costume details, no text, no collage."
        )
        if self.character_image_style:
            prompt += f" Style: {self.character_image_style}."

        try:
            result = self.image_provider.generate(
                ImageGenerationRequest(
                    prompt=prompt,
                    references=request_references,
                    aspect_ratio="1:1",
                )
            )
            image = Image.open(BytesIO(result.image_bytes)).convert("RGB")
            char_dir.mkdir(parents=True, exist_ok=True)
            next_num = self._next_library_iteration(char_dir, prev_file)
            ext = ".webp" if result.mime_type == "image/webp" else ".jpg" if result.mime_type in ("image/jpeg", "image/jpg") else ".png"
            output = char_dir / f"{next_num}{ext}"
            exif = image.getexif()
            embed_image_metadata(exif, f"Character reference for {character.name} (iteration {next_num}). {prompt}")
            image.save(output, "PNG" if ext == ".png" else "WEBP" if ext == ".webp" else "JPEG", exif=exif, quality=95)
            self.theater.storage_changed()
            alias = f"output/artifacts/updated_references/characters/{char_dir.name}/{output.name}"
            return {
                "name": f"{char_dir.name}_{next_num}",
                "alias": alias,
                "path": str(output),
                "title": f"Reference: {character.name} (iteration {next_num})",
                "description": f"Character reference portrait for {character.name} (iteration {next_num}).",
            }
        except (ImageProviderError, OSError, ValueError) as exc:
            logger.warning("[ReferenceManager] Could not create portrait for %s: %s", character.name, exc)
        except Exception:
            logger.exception("[ReferenceManager] Unexpected portrait failure for %s", character.name)
        return None

    def _bind_character_image(self, character: Character) -> None:
        if character.image_reference_path and Path(character.image_reference_path).is_file():
            entry = self._session_reference_entry(character.name, Path(character.image_reference_path))
            character.image_reference = entry["alias"]
            character.image_reference_path = entry["path"]
            return
        requested = character.image_reference
        # A character name is a safe fallback only when an image's name/alias
        # matches exactly or by canonical slug; this never guesses from a semantic description.
        entry = self._reference_entry(requested) or self._reference_entry(character.name)
        source = "existing" if entry else "generated"
        if entry is None:
            entry = self._generate_character_reference(character)
        if entry is None:
            return
        entry = self._session_reference_entry(character.name, Path(entry["path"]))
        character.image_reference = entry.get("alias", "")
        character.image_reference_path = entry.get("path", "")
        character.image_reference_source = source

    def _session_reference_entry(self, name: str, image: Path) -> dict[str, str]:
        """Read authored references in place; copy external imports into the session."""
        if image.parent.resolve() == self.theater.characters_dir().resolve():
            raise ValueError("Character portraits must be inside references/characters/<Character Name>/.")
        if image.resolve().is_relative_to(self.theater.characters_dir().resolve()):
            return {"alias": f"references/characters/{image.relative_to(self.theater.characters_dir()).as_posix()}", "path": str(image)}
        directory = self._character_reference_dir(name)
        if directory is None:
            raise ValueError("Session character directory is required.")
        root = self.characters_dir
        if root is not None and image.resolve().is_relative_to(root.resolve()):
            directory = image.parent
        if image.parent.resolve() != directory.resolve():
            directory.mkdir(parents=True, exist_ok=True)
            destination = directory / f"{get_next_iteration_number(directory)}{image.suffix.lower()}"
            shutil.copy2(image, destination)
            image = destination
        return {
            "alias": f"output/artifacts/updated_references/characters/{directory.name}/{image.name}",
            "path": str(image),
        }

    def _generate_player_reference(
        self,
        player: PlayerCharacter,
        previous_reference_path: str | None = None,
    ) -> dict[str, str] | None:
        if not self.reference_generation_enabled or self.image_provider is None:
            return None
        name_label = player.name or "the protagonist"
        char_dir = self._character_reference_dir(player.name or "player")
        if char_dir is None:
            return None

        prev_file: Path | None = None
        if previous_reference_path and Path(previous_reference_path).is_file():
            prev_file = Path(previous_reference_path)
        else:
            prev_file = get_latest_iteration_file(char_dir)

        root = self.characters_dir
        if prev_file is not None and root is not None and prev_file.resolve().is_relative_to(root.resolve()):
            char_dir = prev_file.parent

        request_references: list[ImageReference] = []
        if prev_file is not None and prev_file.is_file():
            try:
                prev_data = prev_file.read_bytes()
                prev_suffix = prev_file.suffix.lower()
                prev_mime = "image/png" if prev_suffix == ".png" else "image/webp" if prev_suffix == ".webp" else "image/jpeg"
                request_references.append(
                    ImageReference(
                        name=prev_file.name,
                        data=prev_data,
                        mime_type=prev_mime,
                        label=player.name or "Player",
                        kind="character",
                    )
                )
            except OSError as exc:
                logger.warning("[ReferenceManager] Could not read previous reference %s: %s", prev_file, exc)

        prompt = (
            f"Single-character reference portrait of player character {name_label}. "
            f"Appearance: {player.image_description or 'distinctive adventure protagonist'}. "
            "Square head-and-shoulders portrait, clear face and silhouette, neutral background, "
            "consistent costume details, no text, no collage."
        )
        if self.character_image_style:
            prompt += f" Style: {self.character_image_style}."
        try:
            result = self.image_provider.generate(
                ImageGenerationRequest(
                    prompt=prompt,
                    references=request_references,
                    aspect_ratio="1:1",
                )
            )
            image = Image.open(BytesIO(result.image_bytes)).convert("RGB")
            char_dir.mkdir(parents=True, exist_ok=True)
            next_num = self._next_library_iteration(char_dir, prev_file)
            ext = ".webp" if result.mime_type == "image/webp" else ".jpg" if result.mime_type in ("image/jpeg", "image/jpg") else ".png"
            output = char_dir / f"{next_num}{ext}"
            exif = image.getexif()
            embed_image_metadata(exif, f"Player character reference for {name_label} (iteration {next_num}). {prompt}")
            image.save(output, "PNG" if ext == ".png" else "WEBP" if ext == ".webp" else "JPEG", exif=exif, quality=95)
            self.theater.storage_changed()
            alias = f"output/artifacts/updated_references/characters/{char_dir.name}/{output.name}"
            return {
                "name": f"{char_dir.name}_{next_num}",
                "alias": alias,
                "path": str(output),
                "title": f"Reference: {name_label} (iteration {next_num})",
                "description": f"Player character reference portrait for {name_label} (iteration {next_num}).",
            }
        except (ImageProviderError, OSError, ValueError) as exc:
            logger.warning("[ReferenceManager] Could not create portrait for player %s: %s", name_label, exc)
        except Exception:
            logger.exception("[ReferenceManager] Unexpected player portrait failure for %s", name_label)
        return None

    def _bind_player_image(self, player: PlayerCharacter) -> None:
        if player.reference_path and Path(player.reference_path).is_file():
            entry = self._session_reference_entry(player.name or "player", Path(player.reference_path))
            player.reference = entry["alias"]
            player.reference_path = entry["path"]
            return
        requested = player.reference
        entry = self._reference_entry(requested) or (self._reference_entry(player.name) if player.name else None)
        source = "existing" if entry else "generated"
        if entry is None and (player.image_description or player.name):
            entry = self._generate_player_reference(player)
        if entry is None:
            return
        entry = self._session_reference_entry(player.name or "player", Path(entry["path"]))
        player.reference = entry.get("alias") or entry.get("name") or str(entry.get("path", ""))
        player.reference_path = entry.get("path", "")
        player.reference_source = source


    def _bind_character_voice(self, character: Character) -> None:
        if character.voice_id or self.speech_provider is None:
            return
        with self._characters_lock:
            used = {
                str(candidate.voice_id) for candidate in self._characters.values()
                if candidate.voice_id and self._character_key(candidate.name) != self._character_key(character.name)
            }
        try:
            character.voice_id = self.speech_provider.select_voice(
                {"voice_tags": character.voice_tags, "description": self._profile_description(character)},
                exclude=used,
            )
        except Exception as exc:
            logger.warning("[ReferenceManager] Could not select voice for %s: %s", character.name, exc)

    @staticmethod
    def _profile_description(character: Character) -> str:
        return " ".join((
            character.name, character.description, character.personality,
            character.motivation, character.quirk,
        )).strip()

    def _ensure_character_bindings(self, character: Character) -> None:
        self._bind_character_image(character)
        self._bind_character_voice(character)

    def count(self) -> int:
        with self._characters_lock:
            return len(self._characters)

    def get_present_characters(self) -> list[Character]:
        with self._characters_lock:
            return [
                character
                for character in list(self._characters.values())[-self.max_active_characters :]
            ]

    def lookup_character(self, query: str = "", name_only: bool = False) -> CharacterLookupResult:
        """List all session characters or search by name or trait.

        Args:
            query: Search query or prompt to match against session characters.
            name_only: If True, matches characters solely by their canonical name.

        Returns:
            CharacterLookupResult containing matched characters and player.
        """
        with self._characters_lock:
            characters = list(self._characters.values())
        player = self.get_player_character()

        if not characters and player is None:
            return CharacterLookupResult(query=query, characters=[], player=None)

        clean_query = str(query or "").strip().lower()
        matches: list[Character] = characters
        player_matches = False
        if clean_query:
            if name_only:
                matches = []
                for character in characters:
                    char_name = character.name.strip().lower()
                    char_alias = character.alias.strip().lower()
                    if not char_name and not char_alias:
                        continue
                    if char_alias and clean_query in (char_alias, char_alias.replace("_", " ")):
                        matches.append(character)
                        continue
                    query_words = clean_query.replace("_", " ")
                    name_words = char_name.replace("_", " ")
                    if len(char_name) == 1:
                        if clean_query == char_name or query_words == name_words:
                            matches.append(character)
                    else:
                        if (
                            re.search(r"\b" + re.escape(char_name) + r"\b", clean_query)
                            or (len(clean_query) >= 2 and re.search(r"\b" + re.escape(clean_query) + r"\b", char_name))
                            or re.search(r"\b" + re.escape(name_words) + r"\b", query_words)
                            or (len(query_words) >= 2 and re.search(r"\b" + re.escape(query_words) + r"\b", name_words))
                        ):
                            matches.append(character)
                if player is not None:
                    player_name = (player.name or "").strip().lower()
                    player_words = player_name.replace("_", " ")
                    query_words = clean_query.replace("_", " ")
                    if len(player_name) == 1:
                        player_matches = (clean_query == player_name or query_words == player_words)
                    elif len(player_name) >= 2:
                        player_matches = bool(
                            re.search(r"\b" + re.escape(player_name) + r"\b", clean_query)
                            or (len(clean_query) >= 2 and re.search(r"\b" + re.escape(clean_query) + r"\b", player_name))
                            or re.search(r"\b" + re.escape(player_words) + r"\b", query_words)
                            or (len(query_words) >= 2 and re.search(r"\b" + re.escape(query_words) + r"\b", player_words))
                        )
            else:
                terms = re.findall(r"\w+", clean_query)
                matches = []
                for character in characters:
                    searchable = " ".join(
                        [
                            character.name, character.description, character.personality,
                            character.motivation, character.quirk, " ".join(character.voice_tags),
                        ]
                    ).lower()
                    if any(term in searchable for term in terms):
                        matches.append(character)
                if player is not None:
                    player_searchable = " ".join(
                        [player.name, player.image_description, player.reference or ""]
                    ).lower()
                    if any(term in player_searchable for term in terms) or "player" in clean_query:
                        player_matches = True
        else:
            player_matches = player is not None

        return CharacterLookupResult(
            query=query,
            characters=matches,
            player=player if player_matches else None,
        )

    def get_player_character(self) -> PlayerCharacter | None:
        """Return the canonical persisted identity and visual reference for the player character."""
        with self._player_character_lock:
            return self._player_character.model_copy(deep=True) if self._player_character else None

    def get_player_reference(self) -> str | None:
        """Return the canonical image reference identifier for the player character."""
        with self._player_character_lock:
            return self._player_character.reference if self._player_character else None

    def get_character_references(self) -> list[str]:
        """Return unique image references for active characters and player."""
        references: list[str] = []
        player = self.get_player_character()
        if player is not None:
            if player.reference and str(player.reference).strip():
                references.append(str(player.reference).strip())
            if player.reference_path and str(player.reference_path).strip():
                references.append(str(player.reference_path).strip())

        for character in self.get_present_characters():
            if character.image_reference and str(character.image_reference).strip():
                references.append(str(character.image_reference).strip())
            if character.image_reference_path and str(character.image_reference_path).strip():
                references.append(str(character.image_reference_path).strip())

        seen: set[str] = set()
        deduped: list[str] = []
        for r in references:
            key = r.casefold()
            if key not in seen:
                seen.add(key)
                deduped.append(r)
        return deduped

    def set_player_character(
        self, player: PlayerCharacter | None
    ) -> PlayerCharacter | None:
        """Canonically set or replace the player character record."""
        with self._player_character_lock:
            if player is None:
                self._player_character = None
                self._sync_story_state()
                return None
            try:
                p = PlayerCharacter.model_validate(player).model_copy(deep=True)
            except Exception as exc:
                raise ValueError(f"player must be a PlayerCharacter or valid player data: {exc}") from exc
            self._bind_player_image(p)
            self._player_character = p
            result = p.model_copy(deep=True)
        self._sync_story_state()
        return result

    def update_player_character(
        self,
        name: str = "",
        reference: str | None = None,
        image_description: str = "",
        **kwargs: str | None,
    ) -> PlayerCharacter:
        """Update or establish canonical player character identity and visual reference."""
        if not image_description and "description" in kwargs:
            raw_desc = kwargs.get("description")
            image_description = str(raw_desc).strip() if raw_desc is not None else ""
        if reference is None and "image_reference" in kwargs:
            raw_ref = kwargs.get("image_reference")
            reference = str(raw_ref).strip() if raw_ref is not None else None

        with self._player_character_lock:
            existing = self._player_character
            new_name = str(name).strip() if name else (existing.name if existing else "")
            previous_desc = (existing.image_description or "").strip() if existing is not None else ""
            clean_desc = str(image_description).strip()[:500] if image_description else ""
            description_changed = bool(
                clean_desc and existing is not None and previous_desc and clean_desc != previous_desc
            )
            new_desc = clean_desc if clean_desc else (existing.image_description if existing else "")

            explicit_image_ref = bool(reference is not None and str(reference).strip())
            if explicit_image_ref:
                new_ref = str(reference).strip()
                if existing and existing.reference == new_ref and existing.reference_path:
                    ref_path = existing.reference_path
                    ref_source = existing.reference_source
                else:
                    ref_path = None
                    ref_source = None
            elif existing:
                has_existing_image = bool(
                    existing.reference_path and Path(existing.reference_path).is_file()
                )
                if description_changed and self._should_regenerate_reference_image(
                    kind="character",
                    name=new_name or "Player",
                    previous_description=previous_desc,
                    new_description=clean_desc,
                    has_existing_image=has_existing_image,
                ):
                    prev_path = existing.reference_path
                    draft = PlayerCharacter(
                        name=new_name,
                        reference=None,
                        image_description=new_desc,
                        reference_path=None,
                        reference_source=None,
                    )
                    entry = self._generate_player_reference(draft, previous_reference_path=prev_path)
                    if entry is not None:
                        new_ref = entry.get("alias", "")
                        ref_path = entry.get("path", "")
                        ref_source = "generated"
                    else:
                        new_ref = existing.reference
                        ref_path = existing.reference_path
                        ref_source = existing.reference_source
                else:
                    new_ref = existing.reference
                    ref_path = existing.reference_path
                    ref_source = existing.reference_source
            else:
                new_ref = None
                ref_path = None
                ref_source = None

            player = PlayerCharacter(
                name=new_name,
                reference=new_ref,
                image_description=new_desc,
                reference_path=ref_path,
                reference_source=ref_source,
            )
            self._bind_player_image(player)
            self._player_character = player
            result = player.model_copy(deep=True)
        self._sync_story_state()
        return result

    def export_player_character(self) -> PlayerCharacter | None:
        """Export canonical player character state for persistence."""
        with self._player_character_lock:
            if not self._player_character:
                return None
            return self._player_character.model_copy(deep=True)

    def import_player_character(
        self, data: PlayerCharacter | None
    ) -> PlayerCharacter | None:
        """Restore or set canonical player character state from config or persistence."""
        if not data:
            return None
        return self.set_player_character(data)

    def create_or_update_character(
        self,
        name: str,
        description: str = "",
        personality: str = "",
        motivation: str = "",
        quirk: str = "",
        voice_tags: Any = None,
        gender: Optional[str] = None,
        image_reference: str = "",
        **kwargs: Any,
    ) -> Character | None:
        """Generate or update an NPC profile with explicit gender.

        Performs an upsert:
        - If the character already exists, updates all specified fields.
        - If the character is to be created per the story module's views, prioritizes traits
          assigned to that character per the serialized story state for consistency across
          initializations, generating any remaining missing traits.
        """
        clean_name = str(name or "").strip()[:80]
        if not clean_name:
            return None

        with self._reference_activity_scope():
            if not self._initializing_references and self._existing_character(clean_name) is None:
                clean_name = self._reconcile_character_name(
                    clean_name,
                    context=str(description or personality or ""),
                )

            supported_tags = self._supported_voice_tags()

            folders = self._reference_folders(
                self.theater.characters_dir(), self.characters_dir,
            ).get(self._slug_key(clean_name), [])
            profile = self._library_profile(folders, "character.yaml")
            yaml_traits = self._read_character_traits(profile.parent) if profile is not None else None

            # 1. If character already exists, update all fields specified (upsert).
            existing = self._existing_character(clean_name)
            if existing:
                previous_description = existing.description
                clean_desc = str(description).strip()[:500] if description else ""
                description_changed = bool(clean_desc and previous_description and clean_desc != previous_description)
                if description:
                    existing.description = clean_desc
                if personality:
                    existing.personality = str(personality).strip()[:300]
                if motivation:
                    existing.motivation = str(motivation).strip()[:300]
                if quirk:
                    existing.quirk = str(quirk).strip()[:300]

                explicit_image_ref = bool(image_reference and str(image_reference).strip())
                if explicit_image_ref:
                    existing.image_reference = str(image_reference).strip()
                    existing.image_reference_path = None
                    existing.image_reference_source = None
                elif description_changed and self._should_regenerate_reference_image(
                    kind="character",
                    name=existing.name,
                    previous_description=previous_description,
                    new_description=clean_desc,
                    has_existing_image=bool(
                        existing.image_reference_path
                        and Path(existing.image_reference_path).is_file()
                    ),
                ):
                    prev_path = existing.image_reference_path
                    entry = self._generate_character_reference(existing, previous_reference_path=prev_path)
                    if entry is not None:
                        existing.image_reference = entry.get("alias", "")
                        existing.image_reference_path = entry.get("path", "")
                        existing.image_reference_source = "generated"

                clean_gender = ""
                if gender:
                    norm_g = normalize_voice_tags(gender)
                    if norm_g:
                        clean_gender = norm_g[0]
                elif yaml_traits is not None and yaml_traits.gender:
                    clean_gender = yaml_traits.gender

                if voice_tags is not None and (
                    (type(voice_tags) in (list, tuple, set) and len(voice_tags) > 0)
                    or (type(voice_tags) is str and voice_tags.strip())
                ):
                    clean_tags = normalize_voice_tags(voice_tags, supported_tags)
                    tag_gender = _voice_tag_gender(clean_tags)
                    if not clean_gender and tag_gender:
                        clean_gender = tag_gender
                    elif clean_gender and not tag_gender:
                        clean_tags.insert(0, clean_gender)
                    existing.voice_tags = clean_tags
                    if clean_gender:
                        existing.gender = clean_gender
                elif clean_gender:
                    existing.gender = clean_gender
                    updated_tags = [
                        t for t in existing.voice_tags
                        if t not in SUPPORTED_VOICE_TAGS and not t.startswith("gender=")
                    ]
                    updated_tags.insert(0, clean_gender)
                    existing.voice_tags = updated_tags

                self._ensure_character_bindings(existing)
                with self._characters_lock:
                    self._characters[existing.alias] = existing
                self._sync_story_state()
                self._save_character_traits(existing)
                return existing

            # Load authored/session traits only when this character is introduced.
            if yaml_traits is not None:
                description = description or yaml_traits.description
                personality = personality or yaml_traits.personality
                motivation = motivation or yaml_traits.motivation
                quirk = quirk or yaml_traits.quirk
                if yaml_traits.gender:
                    gender = yaml_traits.gender
                voice_tags = yaml_traits.voice_tags or voice_tags

            # 2. Character does not exist yet in memory.
            # Check if traits were assigned per the serialized story state.
            serialized = self._serialized_character(clean_name)

            if serialized is not None:
                clean_name = serialized.name or clean_name
                alias = serialized.alias or self._alias_for_name(clean_name)

                caller_gender = ""
                if gender:
                    norm_g = normalize_voice_tags(gender)
                    if norm_g:
                        caller_gender = norm_g[0]
                caller_tags = normalize_voice_tags(voice_tags, supported_tags)
                serialized_tags = normalize_voice_tags(serialized.voice_tags, supported_tags)

                # Prioritize explicit character.yaml gender, then a persisted character record,
                # then explicit caller/recorder input, then transient StoryState voice hints.
                if yaml_traits is not None and yaml_traits.gender:
                    clean_gender = yaml_traits.gender
                elif serialized.from_character_record:
                    clean_gender = serialized.gender or caller_gender
                else:
                    clean_gender = caller_gender or serialized.gender

                if serialized.from_character_record:
                    clean_tags = serialized_tags or caller_tags
                else:
                    clean_tags = caller_tags or serialized_tags
                tag_gender = _voice_tag_gender(clean_tags)
                if not clean_gender and tag_gender:
                    clean_gender = tag_gender
                elif clean_gender and not tag_gender:
                    clean_tags.insert(0, clean_gender)

                clean_personality = (serialized.personality or personality or "")[:300]
                clean_motivation = (serialized.motivation or motivation or "")[:300]
                clean_quirk = (serialized.quirk or quirk or "")[:300]
                clean_description = (serialized.description or description or "")[:500]

                voice_id = serialized.voice_id
                if image_reference and str(image_reference).strip():
                    clean_image_ref = str(image_reference).strip()
                    image_ref_path = None
                    image_ref_source = None
                else:
                    clean_image_ref = (serialized.image_reference or "").strip()
                    image_ref_path = serialized.image_reference_path if serialized.image_reference else None
                    image_ref_source = serialized.image_reference_source if serialized.image_reference else None
            else:
                alias = self._alias_for_name(clean_name)
                clean_description = str(description or "").strip()[:500]
                clean_personality = str(personality or "").strip()[:300]
                clean_motivation = str(motivation or "").strip()[:300]
                clean_quirk = str(quirk or "").strip()[:300]
                if yaml_traits is not None and yaml_traits.gender:
                    clean_gender = yaml_traits.gender
                else:
                    clean_gender = ""
                    if gender:
                        norm_g = normalize_voice_tags(gender)
                        if norm_g:
                            clean_gender = norm_g[0]

                clean_tags = normalize_voice_tags(voice_tags, supported_tags)
                tag_gender = _voice_tag_gender(clean_tags)
                if not clean_gender and tag_gender:
                    clean_gender = tag_gender
                elif clean_gender and not tag_gender:
                    clean_tags.insert(0, clean_gender)

                voice_id = None
                clean_image_ref = str(image_reference or "").strip()
                image_ref_path = None
                image_ref_source = None

            # 3. If any traits are still missing, generate them via text provider.
            if self.text_response_provider is not None and (
                not clean_personality or not clean_motivation or not clean_tags or not clean_gender
            ):
                elements = self.notepad.get_present_elements() if self.notepad is not None else []
                request = TextResponseRequest(
                    prompt=_CHARACTER_GEN_PROMPT_TEMPLATE.render(
                        name=clean_name,
                        gender=clean_gender,
                        description=clean_description,
                        elements=elements,
                        voice_tag_options=self._format_voice_tag_options(supported_tags),
                    ),
                    system_instruction=(
                        "You generate distinctive characters for interactive adventure stories."
                    ),
                    temperature=0.7,
                )
                try:
                    response = self.text_response_provider.generate(request)
                    raw_text = response.text.strip()
                    if raw_text.startswith("```"):
                        raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
                        raw_text = re.sub(r"\s*```$", "", raw_text)
                    generated = GeneratedCharacterProfile.model_validate_json(raw_text)
                    if not clean_personality and generated.personality:
                        clean_personality = generated.personality.strip()[:300]
                    if not clean_motivation and generated.motivation:
                        clean_motivation = generated.motivation.strip()[:300]
                    if not clean_gender and generated.gender:
                        gen_g = normalize_voice_tags(generated.gender)
                        if gen_g:
                            clean_gender = gen_g[0]
                    if not clean_tags and generated.voice_tags:
                        clean_tags = normalize_voice_tags(generated.voice_tags, supported_tags)
                except Exception as exc:
                    logger.warning("[ReferenceManager] Character profile generation failed: %s", exc)

            clean_personality = clean_personality or "Enigmatic and watchful."
            clean_motivation = clean_motivation or "Survive and prosper in the current scene."
            if not clean_gender:
                clean_gender = clean_tags[0] if clean_tags else "female"
            if not clean_tags:
                clean_tags = [clean_gender]
            elif not _voice_tag_gender(clean_tags):
                clean_tags.insert(0, clean_gender)

            if not clean_quirk:
                existing_quirks = [
                    character.quirk
                    for character in self.get_present_characters()
                    if character.quirk
                ]
                clean_quirk = get_quirk_generator_service().get_random_quirk(
                    exclude=existing_quirks,
                )

            character = Character(
                name=clean_name,
                alias=alias,
                gender=clean_gender,
                description=clean_description,
                personality=clean_personality,
                motivation=clean_motivation,
                quirk=clean_quirk,
                voice_tags=clean_tags,
                voice_id=voice_id,
                image_reference=clean_image_ref or None,
                image_reference_path=image_ref_path,
                image_reference_source=image_ref_source,
            )
            self._ensure_character_bindings(character)
            with self._characters_lock:
                self._characters[character.alias] = character
            self._sync_story_state()

            if image_reference and not character.image_reference_path and character.image_reference != str(image_reference).strip():
                character.image_reference = str(image_reference).strip()
                character.image_reference_path = None
                character.image_reference_source = None
                self._ensure_character_bindings(character)
                with self._characters_lock:
                    self._characters[character.alias] = character
                self._sync_story_state()

            self._save_character_traits(character)
            if not self._initializing_references and self.canvas_manager is not None:
                self.canvas_manager.notify_characters_updated()
            return character

    def _supported_voice_tags(self) -> Mapping[str, tuple[str, ...]]:
        if self.speech_provider is None:
            return {
                "gender": ("female", "male", "nonbinary"),
                "pitch": ("low", "medium", "high"),
            }
        try:
            return self.speech_provider.get_supported_voice_tags()
        except Exception as exc:
            logger.warning("[ReferenceManager] Unable to list speech voice tags: %s", exc)
            return {
                "gender": ("female", "male", "nonbinary"),
                "pitch": ("low", "medium", "high"),
            }

    @staticmethod
    def _format_voice_tag_options(tags: Mapping[str, tuple[str, ...]]) -> str:
        options = [f"- {field}: {', '.join(values)}" for field, values in sorted(tags.items()) if values]
        return "\n".join(options) or "- gender: female, male, nonbinary"

    def apply_character_updates(
        self, updates: Sequence[Character] | None
    ) -> list[Character]:
        if not updates:
            return []
        manifested: list[Character] = []
        for raw_update in updates[:2]:
            try:
                char_update = Character.model_validate(raw_update)
            except Exception as exc:
                logger.warning("[ReferenceManager] Invalid character update ignored: %s (%s)", raw_update, exc)
                continue

            character = self.create_or_update_character(
                name=char_update.name,
                description=char_update.description,
                personality=char_update.personality,
                motivation=char_update.motivation,
                quirk=char_update.quirk,
                voice_tags=char_update.voice_tags,
                gender=char_update.gender,
                image_reference=char_update.image_reference or "",
            )
            if character is not None:
                manifested.append(character)
        return manifested

    def clear_scene(self) -> int:
        """Clear active characters and return the number removed."""
        with self._characters_lock:
            count = len(self._characters)
            self._characters.clear()
        self._sync_story_state()
        return count

    def export_characters(self) -> list[Character]:
        with self._characters_lock:
            return [character.model_copy(deep=True) for character in self._characters.values()]

    def import_characters(
        self,
        characters: Sequence[Character] | None,
    ) -> None:
        """Replace character state from strongly typed character models."""
        if not characters:
            with self._characters_lock:
                self._characters.clear()
            self._sync_story_state()
            return

        imported: dict[str, Character] = {}
        for character in characters:
            try:
                character_model = Character.model_validate(character).model_copy(deep=True)
            except Exception as exc:
                logger.warning("[ReferenceManager] Skipping invalid character record: %s (%s)", character, exc)
                continue

            if not character_model.alias:
                character_model.alias = self._alias_for_name(character_model.name)
            self._ensure_character_bindings(character_model)
            imported[character_model.alias] = character_model

        with self._characters_lock:
            self._characters = imported
        self._sync_story_state()

    def get_character_voice_tags(self, name: str) -> list[str]:
        """Look up normalized voice tags for a character by name."""
        with self._characters_lock:
            char = self._characters.get(str(name))
            if not char:
                normalized = str(name or "").strip().lower()
                char = next((c for alias, c in self._characters.items() if alias.lower() == normalized or c.name.strip().lower() == normalized), None)
            if char:
                tags = list(char.voice_tags) if char.voice_tags else []
                has_gender = any(
                    t in ("male", "female", "nonbinary") or t.startswith("gender=")
                    for t in tags
                )
                if not has_gender and char.gender:
                    tags.insert(0, char.gender)
                return tags
            clean_name = str(name or "").strip()
            folders = self._reference_folders(
                self.theater.characters_dir(), self.characters_dir,
            ).get(self._slug_key(clean_name), [])
            profile = self._library_profile(folders, "character.yaml")
            if profile is not None:
                traits = self._read_character_traits(profile.parent)
                tags = list(traits.voice_tags) if traits.voice_tags else []
                has_gender = any(
                    t in ("male", "female", "nonbinary") or t.startswith("gender=")
                    for t in tags
                )
                if not has_gender and traits.gender:
                    tags.insert(0, traits.gender)
                return tags
            return []

    def get_character_voice_id(self, name: str) -> str | None:
        """Return the manager-owned durable voice identifier for a character."""
        character = self._existing_character(name)
        voice_id = character.voice_id if character else None
        return str(voice_id) if voice_id else None

    def is_character_reference(
        self,
        ref: str,
        resolved_path: Optional[str] = None,
        lookup_result: Optional[CharacterLookupResult] = None,
    ) -> bool:
        """Return True if ref is identified as a character reference."""
        ref_clean = str(ref).strip()
        if not ref_clean:
            return False
        ref_norm = ref_clean.lower()
        ref_stem = Path(ref_clean).stem.lower()

        # 1. Check against acquired characters and player from lookup_result
        if lookup_result is not None:
            for char in lookup_result.characters:
                char_name = char.name.strip().lower()
                char_alias = char.alias.strip().lower()
                char_img_ref = (char.image_reference or "").strip().lower()
                char_path = (char.image_reference_path or "").strip().lower()
                if ref_norm in (char_name, char_alias, char_img_ref, char_path):
                    return True
                if ref_stem in (char_alias, Path(char_img_ref).stem.lower(), Path(char_path).stem.lower()):
                    return True
                if len(char_name) >= 2:
                    ref_words = ref_norm.replace("_", " ").replace("-", " ")
                    if re.search(r"\b" + re.escape(char_name) + r"\b", ref_words):
                        return True

            if lookup_result.player is not None:
                player = lookup_result.player
                player_name = (player.name or "").strip().lower()
                player_ref = (player.reference or "").strip().lower()
                player_path = (player.reference_path or "").strip().lower()
                if ref_norm in (player_name, player_ref, player_path):
                    return True
                if ref_stem in (Path(player_ref).stem.lower(), Path(player_path).stem.lower()):
                    return True
                if len(player_name) >= 2:
                    ref_words = ref_norm.replace("_", " ").replace("-", " ")
                    if re.search(r"\b" + re.escape(player_name) + r"\b", ref_words):
                        return True

        # 2. Check against all known character references from reference_manager
        for c_ref in self.get_character_references():
            c_clean = str(c_ref).strip()
            if ref_norm == c_clean.lower() or ref_stem == Path(c_clean).stem.lower():
                return True
            if resolved_path and os.path.isabs(c_clean):
                norm_c = os.path.normcase(os.path.abspath(c_clean))
                norm_p = os.path.normcase(os.path.abspath(resolved_path))
                if norm_c == norm_p:
                    return True

        # 3. Check character directory or parent directory matching character name
        for target in (ref_clean, resolved_path):
            if not target:
                continue
            p = Path(target)
            if {"characters", "updated_references"}.intersection(part.lower() for part in p.parts):
                return True
            parent_name = p.parent.name
            if parent_name and parent_name.lower() not in ("references", "images", "artifacts", "output", "characters", "."):
                if self.get_latest_reference_path_for_character(parent_name):
                    return True

        # 4. Check explicit character naming tags in filename
        if re.search(r"(^|[_-])(character|player_character|portrait)($|[._-])", ref_norm):
            return True

        return False

    def get_reference_label(
        self,
        ref: str,
        resolved_path: Optional[str] = None,
        lookup_result: Optional[CharacterLookupResult] = None,
    ) -> str:
        """Return a descriptive label for a reference (e.g., character name or clean identifier)."""
        ref_clean = str(ref).strip()
        ref_norm = ref_clean.lower()
        ref_stem = Path(ref_clean).stem.lower()
        resolved_norm = os.path.normcase(os.path.abspath(resolved_path)) if resolved_path else None

        # 1. Check against acquired characters and player from lookup_result
        if lookup_result is not None:
            if lookup_result.player is not None:
                player = lookup_result.player
                player_name = (player.name or "").strip()
                player_ref = (player.reference or "").strip().lower()
                player_path = (player.reference_path or "").strip().lower()
                norm_player_path = os.path.normcase(os.path.abspath(player.reference_path)) if player.reference_path else None

                if (
                    ref_norm in (player_name.lower(), player_ref, player_path)
                    or ref_stem in (Path(player_ref).stem.lower(), Path(player_path).stem.lower())
                    or (resolved_norm is not None and resolved_norm == norm_player_path)
                ):
                    return player_name or "Player"
                if len(player_name) >= 2:
                    ref_words = ref_norm.replace("_", " ").replace("-", " ")
                    if re.search(r"\b" + re.escape(player_name.lower()) + r"\b", ref_words):
                        return player_name

            for char in lookup_result.characters:
                char_name = char.name.strip()
                char_alias = char.alias.strip().lower()
                char_img_ref = (char.image_reference or "").strip().lower()
                char_path = (char.image_reference_path or "").strip().lower()
                norm_char_path = os.path.normcase(os.path.abspath(char.image_reference_path)) if char.image_reference_path else None
                parent_norm = os.path.normcase(Path(resolved_path).parent.name) if resolved_path else ""

                if (
                    ref_norm in (char_name.lower(), char_alias, char_img_ref, char_path)
                    or ref_stem in (char_alias, Path(char_img_ref).stem.lower(), Path(char_path).stem.lower())
                    or (resolved_norm is not None and resolved_norm == norm_char_path)
                    or (parent_norm and parent_norm in (char_name.lower(), char_alias))
                ):
                    return char_name
                if len(char_name) >= 2:
                    ref_words = ref_norm.replace("_", " ").replace("-", " ")
                    if re.search(r"\b" + re.escape(char_name.lower()) + r"\b", ref_words):
                        return char_name

        # 2. Fallback to character directory name if iteration number, or filename stem
        if resolved_path is not None:
            stem = Path(resolved_path).stem
            parent_name = Path(resolved_path).parent.name
            if (stem.isdigit() or stem.startswith("iteration")) and parent_name and parent_name.lower() not in ("references", "images", "artifacts", "output", "."):
                return parent_name
            return stem
        return Path(ref_clean).stem or ref_clean

    def get_reference_description(
        self,
        ref: str,
        resolved_path: Optional[str] = None,
        lookup_result: Optional[CharacterLookupResult] = None,
    ) -> str:
        """Return the authored or inferred visual description for a reference."""
        ref_clean = str(ref).strip()
        ref_norm = ref_clean.lower()
        ref_stem = Path(ref_clean).stem.lower()
        resolved_norm = os.path.normcase(os.path.abspath(resolved_path)) if resolved_path is not None else None

        if lookup_result is not None:
            if lookup_result.player is not None:
                player = lookup_result.player
                player_name = (player.name or "").strip()
                player_ref = (player.reference or "").strip().lower()
                player_path = (player.reference_path or "").strip().lower()
                norm_player_path = (
                    os.path.normcase(os.path.abspath(player.reference_path))
                    if player.reference_path is not None
                    else None
                )
                if (
                    ref_norm in (player_name.lower(), player_ref, player_path)
                    or ref_stem in (Path(player_ref).stem.lower(), Path(player_path).stem.lower())
                    or (resolved_norm is not None and resolved_norm == norm_player_path)
                ):
                    desc = player.image_description.strip()
                    if desc:
                        return desc

            for char in lookup_result.characters:
                char_name = char.name.strip()
                char_alias = char.alias.strip().lower()
                char_img_ref = (char.image_reference or "").strip().lower()
                char_path = (char.image_reference_path or "").strip().lower()
                norm_char_path = (
                    os.path.normcase(os.path.abspath(char.image_reference_path))
                    if char.image_reference_path is not None
                    else None
                )
                parent_norm = (
                    os.path.normcase(Path(resolved_path).parent.name)
                    if resolved_path is not None
                    else ""
                )
                if (
                    ref_norm in (char_name.lower(), char_alias, char_img_ref, char_path)
                    or ref_stem in (char_alias, Path(char_img_ref).stem.lower(), Path(char_path).stem.lower())
                    or (resolved_norm is not None and resolved_norm == norm_char_path)
                    or (parent_norm and parent_norm in (char_name.lower(), char_alias))
                ):
                    desc = char.description.strip()
                    if desc:
                        return desc

        key = self._slug_key(ref_clean)
        if key in self._scene_descriptions and self._scene_descriptions[key].strip():
            return self._scene_descriptions[key].strip()

        if resolved_path is not None:
            resolved_p = Path(resolved_path)
            if resolved_p.is_file():
                parent_dir = resolved_p.parent
                traits = self._read_character_traits(parent_dir)
                if traits.description.strip():
                    return traits.description.strip()
                metadata_desc = extract_image_metadata_description(str(resolved_p)).strip()
                if metadata_desc:
                    return metadata_desc
                prompt_desc = extract_image_prompt(str(resolved_p)).strip()
                if prompt_desc:
                    return prompt_desc

        return ""

    @staticmethod
    def _extract_tag_description(tag: str, context: str) -> str:
        """Extract the sentence containing <tag> from context as a plain description."""
        escaped_tag = re.escape(tag)
        pattern = re.compile(rf"([^.!?\n]*<[\s_]*{escaped_tag}[\s_]*>[^.!?\n]*)", re.IGNORECASE)
        match = pattern.search(context)
        if match is not None:
            raw_desc = match.group(1).strip()
            return re.sub(r"<([^<>]+)>", r"\1", raw_desc).strip()
        return tag

    def generate_references_from_context(
        self,
        context: str,
        visual: Optional[ImagePathResolver] = None,
        skipped_tags: Optional[set[str]] = None,
    ) -> dict[str, str]:
        """Extract missing reference tags from context, classify as characters, scenes, or skip, and generate them immediately."""
        if type(context) is not str:
            raise ValueError("context must be a string.")
        if not self.reference_generation_enabled:
            return {}
        if not context.strip():
            return {}

        reconciled_context, _ = self.reconcile_prompt_references(context, visual=visual)
        raw_tags = re.findall(r"<([^<>]+)>", reconciled_context)
        tags = list(dict.fromkeys(name.strip() for name in raw_tags if name.strip()))
        if not tags:
            return {}
        context = reconciled_context

        new_tags: list[str] = []
        for tag in tags:
            tag_cf = tag.casefold()
            if tag_cf.startswith("canvas_capture") or tag_cf in ("capture", "canvascapture"):
                continue
            if self.get_character_visual_path(tag) is not None:
                continue
            if self.get_scene_visual_path(tag) is not None:
                continue
            if self.get_canvas_capture_path(tag) is not None:
                continue
            if visual is not None and visual.resolve_image_path(tag) is not None:
                continue
            new_tags.append(tag)

        if not new_tags:
            return {}

        if self._decision_provider is not None:
            questions: list[DecisionQuestion] = []
            clean_tags: dict[str, str] = {}
            for tag in new_tags:
                clean = re.sub(r"[^a-zA-Z0-9_]", "", tag)
                clean_tags[tag] = clean
                questions.append(
                    ChoiceQuestion(
                        name=f"tag_{clean}",
                        instructions=(
                            f"Classify <{tag}>: choose 'character' only for a specific, named individual "
                            "(proper name or unique title + name) that warrants a persistent portrait; "
                            f"choose 'scene' only for a specific, named location/setting; {_REF_SKIP_CRITERIA}"
                        ),
                        choices=("character", "scene", "skip"),
                    )
                )
                questions.append(
                    ChoiceQuestion(
                        name=f"{clean}_gender",
                        instructions=f"Select <{tag}>'s vocal gender presentation for speech synthesis.",
                        choices=("female", "male", "nonbinary"),
                    )
                )
                questions.append(
                    ChoiceQuestion(
                        name=f"{clean}_pitch",
                        instructions=f"Select the best vocal pitch register for <{tag}>.",
                        choices=("low", "medium", "high"),
                    )
                )
                questions.append(
                    ChoiceQuestion(
                        name=f"{clean}_quirk",
                        instructions=f"Choose the most fitting roleplay quirk for <{tag}> from the available pool.",
                        choices=(
                            "Speaks in hushed, measured cadences",
                            "Constantly clears throat nervously",
                            "Laughs boisterously at inappropriate moments",
                            "Clips every sentence with icy precision",
                        ),
                    )
                )

            request = DecisionRequest(
                input_text=context,
                questions=questions,
            )
            decision_result = self._decision_provider.decide(request)

            def _register_decision_reference(tag: str) -> tuple[str, Optional[str], bool]:
                clean = clean_tags[tag]
                desc = self._extract_tag_description(tag, context)
                tag_choice = decision_result.get_choice(f"tag_{clean}").choice.strip().lower()
                if tag_choice == "character":
                    gender = decision_result.get_choice(f"{clean}_gender").choice
                    pitch = decision_result.get_choice(f"{clean}_pitch").choice
                    quirk = decision_result.get_choice(f"{clean}_quirk").choice
                    char = self.create_or_update_character(
                        name=tag,
                        description=desc,
                        personality=desc or f"Adventure character {tag}.",
                        motivation="Participate in the adventure scene.",
                        quirk=quirk,
                        gender=gender,
                        voice_tags=[gender, pitch],
                    )
                    if char is not None:
                        return tag, self.get_character_visual_path(char.name), False
                    return tag, None, False
                elif tag_choice == "scene":
                    entry = self.create_or_update_scene(name=tag, description=desc)
                    path: Optional[str] = None
                    if entry is not None:
                        path = entry.get("path")
                        if path is None:
                            path = self.get_scene_visual_path(tag)
                    return tag, path, False
                return tag, None, True

            generated_references: dict[str, str] = {}
            max_workers = min(len(new_tags), 8)
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = [executor.submit(_register_decision_reference, tag) for tag in new_tags]
                for future in futures:
                    tag, path, was_skipped = future.result()
                    if was_skipped and skipped_tags is not None:
                        skipped_tags.add(tag)
                    elif path is not None:
                        generated_references[tag] = path
            return generated_references

        if self.text_response_provider is None:
            logger.debug(
                "[ReferenceManager] No decision or text classifier configured; skipping %s tag(s).",
                len(new_tags),
            )
            if skipped_tags is not None:
                skipped_tags.update(new_tags)
            return {}

        llm_classifications: dict[str, tuple[Literal["character", "scene", "skip"], str]] = {}
        try:
            request = TextResponseRequest(
                prompt=_REF_CLASSIFICATION_PROMPT_TEMPLATE.render(
                    context=context,
                    tags=new_tags,
                    skip_criteria=_REF_SKIP_CRITERIA,
                ),
                system_instruction=(
                    "You classify story and scene elements from interactive adventures. "
                    "Categorize reference tags as 'character', 'scene', or 'skip' (for generic, unnamed, "
                    "or background characters/roles), and provide a brief description."
                ),
                temperature=0.2,
            )
            response = self.text_response_provider.generate(request)
            raw_text = response.text.strip()
            if raw_text.startswith("```"):
                raw_text = re.sub(r"^```(?:json)?\s*", "", raw_text)
                raw_text = re.sub(r"\s*```$", "", raw_text)
            parsed_items: list[RefClassificationItem] = []
            if raw_text.startswith("["):
                parsed_items = [RefClassificationItem.model_validate(item) for item in json.loads(raw_text)]
            else:
                parsed_res = RefClassificationResult.model_validate_json(raw_text)
                parsed_items = parsed_res.classifications
            for item in parsed_items:
                item_type_str = item.type.lower().strip()
                item_type: Literal["character", "scene", "skip"]
                if any(w in item_type_str for w in ("skip", "ignore", "none", "generic")):
                    item_type = "skip"
                elif any(w in item_type_str for w in ("scene", "location", "place", "setting", "environment")):
                    item_type = "scene"
                else:
                    item_type = "character"
                llm_classifications[item.name.strip().casefold()] = (item_type, item.description.strip())
        except Exception as exc:
            logger.warning("[ReferenceManager] Reference classification via text provider failed: %s", exc)

        classifications: dict[str, tuple[Literal["character", "scene", "skip"], str]] = {}
        for tag in new_tags:
            tag_cf = tag.casefold()
            if tag_cf in llm_classifications:
                classifications[tag] = llm_classifications[tag_cf]
            else:
                classifications[tag] = ("skip", "")

        def _generate_single_reference(tag: str) -> tuple[str, Optional[str], bool]:
            tag_type, desc = classifications[tag]
            if tag_type == "skip":
                logger.debug("[ReferenceManager] Skipping reference generation for generic/unnamed tag '<%s>'.", tag)
                return tag, None, True
            if tag_type == "character":
                char = self.create_or_update_character(
                    name=tag,
                    description=desc,
                    personality=desc or f"Adventure character {tag}.",
                    motivation="Participate in the adventure scene.",
                    gender="nonbinary",
                    voice_tags=["nonbinary"],
                )
                if char is not None:
                    return tag, self.get_character_visual_path(char.name), False
                return tag, None, False
            else:
                entry = self.create_or_update_scene(name=tag, description=desc)
                path: Optional[str] = None
                if entry is not None:
                    path = entry.get("path")
                    if path is None:
                        path = self.get_scene_visual_path(tag)
                return tag, path, False

        generated_references: dict[str, str] = {}
        max_workers = min(len(new_tags), 8)
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(_generate_single_reference, tag) for tag in new_tags]
            for future in futures:
                tag, path, was_skipped = future.result()
                if was_skipped and skipped_tags is not None:
                    skipped_tags.add(tag)
                elif path is not None:
                    generated_references[tag] = path

        return generated_references

    def _is_scene_reference(
        self,
        ref: str,
        resolved_path: Optional[str] = None,
    ) -> bool:
        """Return True if ref is identified as a scene reference."""
        ref_clean = str(ref).strip()
        if ref_clean and self.get_latest_reference_path_for_scene(ref_clean) is not None:
            return True
        if resolved_path:
            norm_path = os.path.normcase(os.path.abspath(resolved_path))
            for scene_path in self.available_scene_images().values():
                if os.path.normcase(os.path.abspath(scene_path)) == norm_path:
                    return True
        for target in (ref_clean, resolved_path):
            if not target:
                continue
            if "scenes" in {part.lower() for part in Path(target).parts}:
                return True
        return False

    def _infer_reference_kind(
        self,
        ref: str,
        resolved_path: str,
        lookup_result: Optional[CharacterLookupResult] = None,
    ) -> ImageReferenceKind:
        if self._is_scene_reference(ref=ref, resolved_path=resolved_path):
            return "scene"
        if self.is_character_reference(ref=ref, resolved_path=resolved_path, lookup_result=lookup_result):
            return "character"
        if self.get_canvas_capture_path(ref) is not None:
            return "capture"
        return "reference"

    def resolve_provider_references(
        self,
        reference_images: Union[list[str], str, None] = None,
        prompt: str = "",
        visual: Optional[ImagePathResolver] = None,
        caller_label: str = "ReferenceManager",
        ignored_tags: Optional[set[str]] = None,
    ) -> tuple[list[ImageReference], Optional[str]]:
        """Attach prompt character visuals and caller references, deduplicated by name and path."""
        resolved_refs: list[tuple[str, str, ImageReferenceKind | None]] = []
        seen_keys: set[str] = set()
        seen_paths: set[str] = set()
        ignored_cf = {tag.strip().casefold() for tag in ignored_tags} if ignored_tags else set()
        lookup_result: Optional[CharacterLookupResult] = None
        reconciled_prompt, _ = self.reconcile_prompt_references(prompt, visual=visual)
        tagged_names = list(dict.fromkeys(name.strip() for name in re.findall(r"<([^<>]+)>", reconciled_prompt) if name.strip()))

        if tagged_names:
            for name in tagged_names:
                ref_kind: ImageReferenceKind | None = None
                path = self.get_character_visual_path(name)
                if path is not None:
                    ref_kind = "character"
                if path is None:
                    path = self.get_scene_visual_path(name)
                    if path is not None:
                        ref_kind = "scene"
                if path is None:
                    path = self.get_canvas_capture_path(name)
                    if path is not None:
                        ref_kind = "capture"
                if path is None and visual is not None:
                    path = visual.resolve_image_path(name)
                if path is None:
                    if not self.reference_generation_enabled or name.casefold() in ignored_cf:
                        continue
                    return [], f"Error: Character visual '<{name}>' not found. Use an available character name."
                normalized = os.path.normcase(os.path.abspath(path))
                if normalized not in seen_paths:
                    seen_paths.add(normalized)
                    seen_keys.add(name.casefold())
                    resolved_refs.append((name, path, ref_kind))
        else:
            lookup_result = self.lookup_character(prompt, name_only=True)
            for ref in lookup_result.get_character_references():
                ref_clean = str(ref).strip()
                ref_key = ref_clean.casefold()
                if not ref_key or ref_key in seen_keys:
                    continue
                ref_path = ref_clean if os.path.isfile(ref_clean) else self.get_latest_reference_path_for_character(ref_clean)
                if not ref_path and visual is not None:
                    ref_path = visual.resolve_image_path(ref_clean)
                if ref_path:
                    norm_path = os.path.normcase(os.path.abspath(ref_path))
                    if norm_path not in seen_paths:
                        seen_keys.add(ref_key)
                        seen_paths.add(norm_path)
                        resolved_refs.append((ref_clean, ref_path, "character"))
                else:
                    logger.debug(f"[{caller_label}] Character reference '{ref_clean}' could not be resolved; skipping.")

        with self._canvas_captures_lock:
            known_captures = list(self._canvas_captures.items())
        for cap_handle, cap_path in known_captures:
            if cap_handle in seen_keys or cap_handle in ("canvas_capture", "canvascapture", "capture"):
                continue
            if re.search(r"\b" + re.escape(cap_handle) + r"\b", prompt, re.IGNORECASE):
                if Path(cap_path).is_file():
                    norm_path = os.path.normcase(os.path.abspath(cap_path))
                    if norm_path not in seen_paths:
                        seen_paths.add(norm_path)
                        seen_keys.add(cap_handle.casefold())
                        resolved_refs.append((cap_handle, cap_path, "capture"))

        has_character_references = bool(resolved_refs)

        ref_list = _normalize_reference_image_list(reference_images)

        for ref in ref_list:
            ref_key = ref.casefold()
            ref_kind = None
            ref_path = self.get_latest_reference_path_for_character(ref)
            if ref_path is not None:
                ref_kind = "character"
            if not ref_path and visual is not None:
                ref_path = visual.resolve_image_path(ref)
            if not ref_path:
                ref_path = self.get_canvas_capture_path(ref)
                if ref_path is not None:
                    ref_kind = "capture"

            if not ref_path:
                if has_character_references and self.is_character_reference(
                    ref,
                    lookup_result=lookup_result,
                ):
                    continue
                logger.error(f"[{caller_label}] Reference image '{ref}' not found.")
                return [], f"Error: Reference image '{ref}' not found."

            norm_path = os.path.normcase(os.path.abspath(ref_path))
            if norm_path in seen_paths or ref_key in seen_keys:
                continue

            if has_character_references and self.is_character_reference(
                ref,
                resolved_path=ref_path,
                lookup_result=lookup_result,
            ):
                logger.debug(f"[{caller_label}] Caller character reference '{ref}' overridden by reference_manager.")
                continue

            seen_keys.add(ref_key)
            seen_paths.add(norm_path)
            resolved_refs.append((ref, ref_path, ref_kind))

        provider_references: list[ImageReference] = []
        for ref_name, reference_path, explicit_kind in resolved_refs:
            if "stamps" in {part.casefold() for part in Path(reference_path).resolve().parts}:
                return [], f"Error: Stamp '{ref_name}' is a canvas token and cannot be used as an image-generation reference."
            try:
                data = Path(reference_path).read_bytes()
            except OSError as exc:
                logger.error(f"[{caller_label}] Error loading reference image {reference_path}: {exc}")
                return [], f"Error loading reference image '{ref_name}'."

            suffix = Path(reference_path).suffix.lower()
            mime_type = {".png": "image/png", ".webp": "image/webp"}.get(suffix, "image/jpeg")
            label = self.get_reference_label(
                ref=ref_name,
                resolved_path=reference_path,
                lookup_result=lookup_result,
            )
            if tagged_names and ref_name in tagged_names:
                label = ref_name
            elif self.get_canvas_capture_path(ref_name) is not None:
                label = ref_name
            resolved_kind = explicit_kind or self._infer_reference_kind(
                ref=ref_name,
                resolved_path=reference_path,
                lookup_result=lookup_result,
            )
            provider_references.append(
                ImageReference(
                    name=Path(reference_path).name,
                    data=data,
                    mime_type=mime_type,
                    label=label,
                    description=self.get_reference_description(ref=ref_name, resolved_path=reference_path, lookup_result=lookup_result) or None,
                    kind=resolved_kind,
                )
            )

        if provider_references:
            logger.debug(f"[{caller_label}] Adapted prompt with {len(provider_references)} reference images by bytes.")
            logger.debug(f"[{caller_label}] provider references: {[p.name for p in provider_references]}")

        return provider_references, None


def _normalize_reference_image_list(reference_images: Union[list[str], str, None]) -> list[str]:
    if not reference_images:
        return []
    if type(reference_images) is str:
        return [r.strip() for r in reference_images.split(",") if r.strip()]
    return [str(r).strip() for r in reference_images if str(r).strip()]


__all__ = [
    "Character",
    "PlayerCharacter",
    "CharacterLookupResult",
    "ReferenceManager",
    "DEFAULT_MAX_ACTIVE_CHARACTERS",
    "MAX_ACTIVE_CHARACTERS",
    "SUPPORTED_VOICE_TAGS",
    "normalize_voice_tags",
    "ImagePathResolver",
    "RefClassificationItem",
    "RefClassificationResult",
]
