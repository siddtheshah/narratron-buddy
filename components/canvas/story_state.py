"""Persisted story-planning, spoken-scene, and dialogue state."""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
import logging
import math
from pathlib import Path
import re
import tempfile
import threading
from dataclasses import dataclass
from typing import Any, Literal, Optional, TYPE_CHECKING

from pydantic import BaseModel, JsonValue, TypeAdapter

from components.story.input_gathering_cycle import StoryInputGatheringCycle
from components.story.output_display_cycle import OutputCheckpoint, StoryOutput, StoryOutputDisplayCycle

if TYPE_CHECKING:
    from services.sound_effects_catalog import SoundEffectsCatalog
    from services.text_beautifier import TextBeautifier

from providers import (
    ChoiceQuestion,
    DecisionProvider,
    DecisionProviderError,
    DecisionQuestion,
    DecisionRequest,
    PredicateQuestion,
    SoundEffectsGenerationRequest,
    SoundEffectsProvider,
    SoundEffectsProviderError,
    SpeechProvider,
    SpeechProviderError,
    SpeechSynthesisRequest,
    SpeechSynthesisResult,
)

logger = logging.getLogger("components.canvas_state")

MAX_PARALLEL_SCENE_SPEECH = 4
MAX_SCENE_NARRATION_CHARS = 2_000
DEFAULT_SCENE_SOUND_EFFECT_DURATION_SECONDS = 2.0

_SOUND_EFFECT_EXTENSION_BY_MIME: dict[str, str] = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/flac": "flac",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "audio/webm": "webm",
}

_SOUND_EFFECT_MIME_BY_EXTENSION: dict[str, str] = {
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".webm": "audio/webm",
}


@dataclass(frozen=True)
class SceneSoundEffectClip:
    cue: str
    audio_bytes: bytes
    mime_type: str


@dataclass
class PlayerCharacterState:
    name: str = ""
    image_description: str = ""
    reference: Optional[str] = None


@dataclass
class CharacterState:
    name: str = ""
    personality: str = ""
    motivation: str = ""
    quirk: str = ""
    image_reference: Optional[str] = None

    def __getitem__(self, key: str) -> str | None:
        if key == "name":
            return self.name
        if key == "personality":
            return self.personality
        if key == "motivation":
            return self.motivation
        if key == "quirk":
            return self.quirk
        if key == "image_reference":
            return self.image_reference
        raise KeyError(key)

    def get(self, key: str, default: str | None = None) -> str | None:
        if key == "name":
            return self.name
        if key == "personality":
            return self.personality
        if key == "motivation":
            return self.motivation
        if key == "quirk":
            return self.quirk
        if key == "image_reference":
            return self.image_reference
        return default





def speaker_key(speaker: str) -> str:
    return re.sub(r"\s+", " ", str(speaker or "Narrator").strip()).casefold()[:80] or "narrator"


def normalize_character_models(state: dict[str, Any]) -> dict[str, Any]:
    """Serialize Pydantic character records at the canvas persistence edge."""
    normalized = dict(state)
    characters = normalized.get("characters")
    if not isinstance(characters, list):
        return normalized
    normalized["characters"] = [
        character.model_dump(exclude_none=True) if isinstance(character, BaseModel) else dict(character)
        for character in characters
        if isinstance(character, (BaseModel, dict))
    ]
    return normalized


class StoryState:
    """Store scenes, leaving narration and dialogue unstyled without a beautifier."""

    def __init__(
        self,
        persist: Callable[[], None] | None = None,
        notify_changed: Callable[..., None] | None = None,
        publish_audio_fn: Callable[[dict[str, Any]], None] | None = None,
        *,
        text_beautifier: TextBeautifier | None = None,
        adventure_mode: bool = False,
        cycle_length: float = 15.0,
        output_cycle_duration: float = 15.0,
    ) -> None:
        self.cycle = StoryInputGatheringCycle(cycle_length)
        self.output_cycle = StoryOutputDisplayCycle(self._present_scene, self._output_changed, output_cycle_duration)
        self.adventure_mode: bool = adventure_mode
        self._persist = persist
        self._notify_changed = notify_changed
        self.publish_audio_fn = publish_audio_fn
        self.story_planning_state: dict[str, Any] = {}
        self.scene_dialogue: list[dict[str, Any]] = []
        self.narration = ""
        self.narration_spans: list[dict[str, Any]] = []
        self.character_voice_assignments: dict[str, str] = {}
        self.character_voice_tags: dict[str, list[str]] = {}
        self.text_beautifier = text_beautifier
        self._speech_provider: SpeechProvider | None = None
        self._narration_speech_provider: SpeechProvider | None = None
        self._scene_speech_enabled = False
        self._character_voicing_enabled = True
        self._narration_voicing_enabled = False
        self._narration_voice: str | None = None
        self._accent_augmentation = True
        self._gender_augmentation = True
        self._scene_sound_effects_enabled = False
        self._sound_effects_provider: SoundEffectsProvider | None = None
        self._sound_effects_decision_provider: DecisionProvider | None = None
        self._sound_effects_catalog: SoundEffectsCatalog | None = None
        self._sound_effects_duration_seconds: float = DEFAULT_SCENE_SOUND_EFFECT_DURATION_SECONDS
        self.on_sound_effect_used: Callable[[str], None] | None = None
        self._speech_executor: ThreadPoolExecutor | None = None
        self._speech_lock = threading.Lock()
        # Incremented immediately to invalidate in-flight synthesis work.
        # It is never sent to clients until the corresponding scene commits.
        self._active_speech_generation = 0
        # The active generation whose narration/dialogue is in the latest
        # canvas payload. Clients may play audio only for this generation.
        self.committed_scene_speech_generation = 0
        self.last_die_roll: dict[str, Any] | None = None
        self.player_character: Optional[PlayerCharacterState] = None
        self.characters: dict[str, CharacterState] = {}
        self.character_references: list[str] = []

    @property
    def input_cycle(self) -> StoryInputGatheringCycle:
        """Explicit name for the input cycle; ``cycle`` remains a compatibility alias."""
        return self.cycle

    def _output_changed(self) -> None:
        if self._persist:
            self._persist()
        if self._notify_changed:
            self._notify_changed("latest")

    def load(
        self,
        data: dict[str, object] | None = None,
        *,
        persist: Callable[[], None] | None = None,
        notify_changed: Callable[..., None] | None = None,
        character_lookup: Callable[[str], Any] | None = None,
        provider: SpeechProvider | None = None,
        **kwargs: Any,
    ) -> None:
        if persist is not None:
            self._persist = persist
        if notify_changed is not None:
            self._notify_changed = notify_changed
        if provider is not None:
            self.enable_scene_speech(provider)

        if data is None or not isinstance(data, dict):
            return

        planning = data.get("story_planning_state")
        if isinstance(planning, dict):
            self.story_planning_state = normalize_character_models(planning)

        dialogue = data.get("scene_dialogue")
        if isinstance(dialogue, list):
            self.scene_dialogue = [dict(x) for x in dialogue if isinstance(x, dict)]

        if "narration" in data:
            self.narration = str(data.get("narration") or "")

        spans = data.get("narration_spans")
        if isinstance(spans, list):
            self.narration_spans = [dict(x) for x in spans if isinstance(x, dict)]

        assignments = data.get("character_voice_assignments")
        if isinstance(assignments, dict):
            self.character_voice_assignments = {str(k): str(v) for k, v in assignments.items()}

        tags = data.get("character_voice_tags")
        if isinstance(tags, dict):
            self.character_voice_tags = {
                speaker_key(k): [str(t) for t in v] if isinstance(v, (list, tuple)) else [str(v)]
                for k, v in tags.items()
            }

        # Accept the short-lived original field while restoring older local
        # theater state, but persist the explicit name below.
        generation = data.get("committed_scene_speech_generation", data.get("scene_speech_generation"))
        if isinstance(generation, int) and generation >= 0:
            self.committed_scene_speech_generation = generation
            with self._speech_lock:
                self._active_speech_generation = max(self._active_speech_generation, generation)

        if "player_character" in data and isinstance(data["player_character"], dict):
            pc_data = data["player_character"]
            self.player_character = PlayerCharacterState(
                name=str(pc_data.get("name") or ""),
                image_description=str(pc_data.get("image_description") or ""),
                reference=pc_data.get("reference"),
            )
        if "characters" in data and isinstance(data["characters"], dict):
            chars_data = data["characters"]
            self.characters = {
                name: CharacterState(
                    name=str(c.get("name") or name),
                    personality=str(c.get("personality") or ""),
                    motivation=str(c.get("motivation") or ""),
                    quirk=str(c.get("quirk") or ""),
                    image_reference=c.get("image_reference"),
                )
                for name, c in chars_data.items()
                if isinstance(c, dict)
            }
        if "character_references" in data and isinstance(data["character_references"], list):
            self.character_references = [str(r) for r in data["character_references"]]

        output_state = data.get("story_output_state")
        if output_state is not None:
            self.output_cycle.restore(OutputCheckpoint.model_validate(output_state))

    def serialize(self) -> dict[str, JsonValue]:
        result: dict[str, JsonValue] = {
            "story_cycle": self.cycle.payload(),
            "story_input_cycle": self.input_cycle.payload(),
            "story_output_cycle": self.output_cycle.payload(),
            "story_output_state": self.output_cycle.snapshot(),
            "story_planning_state": self.story_planning_state,
            "scene_dialogue": self.scene_dialogue,
            "narration": self.narration,
            "narration_spans": self.narration_spans,
            "character_voice_assignments": self.character_voice_assignments,
            "character_voice_tags": self.character_voice_tags,
            "committed_scene_speech_generation": self.committed_scene_speech_generation,
        }
        if self.player_character is not None:
            result["player_character"] = {
                "name": self.player_character.name,
                "image_description": self.player_character.image_description,
                "reference": self.player_character.reference,
            }
        if self.characters:
            result["characters"] = {
                name: {
                    "name": c.name,
                    "personality": c.personality,
                    "motivation": c.motivation,
                    "quirk": c.quirk,
                    "image_reference": c.image_reference,
                }
                for name, c in self.characters.items()
            }
        if self.character_references:
            result["character_references"] = list(self.character_references)
        return result
    def payload(self) -> dict[str, JsonValue]:
        result = self.serialize()
        result.pop("story_output_state")
        return result

    def set_scene(
        self,
        narration: str,
        dialogue: list[dict[str, JsonValue]],
        *,
        sequence: int | None = None,
        sound_effect: str | None = None,
    ) -> None:
        """Stage narration and dialogue together, ordered by their originating input."""
        self.output_cycle.submit(narration, dialogue, sequence, sound_effect=sound_effect)

    def _present_scene(self, output: StoryOutput) -> None:
        """Prepare and commit a promoted scene before its checkpoint is published.

        Keeping beautification ahead of the state mutation prevents clients from
        rendering the plain scene and then restarting it when styled spans arrive.
        """
        scene_narration = output.narration.strip()[:MAX_SCENE_NARRATION_CHARS]
        scene_dialogue = [dict(item) for item in output.dialogue][:3]
        scene_sound_effect = output.sound_effect.strip() if output.sound_effect and output.sound_effect.strip() else None
        narration_spans: list[dict[str, JsonValue]] = []
        beautifier = self.text_beautifier

        # Apply responder-provided voice tags for speakers without established tags
        # before TTS voice selection runs.
        pending_voice_tags: dict[str, list[str]] = {}
        for line in scene_dialogue:
            raw_tags = line.get("voice_tags")
            speaker = str(line.get("speaker") or "").strip()
            if speaker and type(raw_tags) is list and raw_tags and not self.get_character_voice_tags(speaker):
                cleaned = [str(t).strip() for t in raw_tags if str(t).strip()]
                if cleaned and speaker not in pending_voice_tags:
                    pending_voice_tags[speaker] = cleaned
        if pending_voice_tags:
            self.update_character_voice_tags(pending_voice_tags)

        logger.info("[StoryState] New scene: %s", scene_narration)
        logger.info("[StoryState] New dialogue: %s", scene_dialogue)

        narrator_can_speak = bool(
            self._scene_speech_enabled
            and self._narration_voicing_enabled
            and (self._narration_speech_provider is not None or self._speech_provider is not None)
        )
        character_can_speak = bool(
            self._scene_speech_enabled
            and self._character_voicing_enabled
            and self._speech_provider is not None
        )
        sfx_can_play = bool(
            self._scene_sound_effects_enabled
            and scene_sound_effect is not None
            and self._sound_effects_provider is not None
            and self._sound_effects_decision_provider is not None
        )
        speech_enabled = narrator_can_speak or character_can_speak
        if speech_enabled or sfx_can_play:
            if scene_sound_effect is not None:
                generation = self.dispatch(
                    scene_dialogue,
                    scene_narration=scene_narration,
                    sound_effect=scene_sound_effect,
                )
            else:
                generation = self.dispatch(scene_dialogue, scene_narration=scene_narration)
        else:
            # A silent scene must still invalidate audio being synthesized for
            # its predecessor and give canvas a newer generation to render.
            generation = self.cancel()

        if beautifier and (scene_narration or scene_dialogue):
            logger.info(
                "[StoryState] Requesting scene text beautification (narration=%d chars, dialogue=%d line(s))",
                len(scene_narration),
                len(scene_dialogue),
            )
            try:
                beautified = TypeAdapter(dict[str, JsonValue]).validate_python(
                    beautifier.beautify_scene(scene_narration, scene_dialogue),
                )
                records = TypeAdapter(list[dict[str, JsonValue]])
                narration_spans = records.validate_python(beautified.get("narration_spans", []))
                scene_dialogue = records.validate_python(beautified.get("dialogue", scene_dialogue))[:3]
                logger.info(
                    "Scene beautification produced %d narration span(s) and %d dialogue line(s)",
                    len(narration_spans),
                    len(scene_dialogue),
                )
            except Exception as exc:
                logger.warning("Scene text beautification failed: %s", exc)

        self.narration = scene_narration
        self.narration_spans = narration_spans
        self.scene_dialogue = scene_dialogue
        self.committed_scene_speech_generation = generation
    def record_die_roll(self, roll: dict[str, Any]) -> None:
        """Record the latest die roll in story state and notify canvas clients."""
        self.last_die_roll = dict(roll) if isinstance(roll, dict) else None
        if self._notify_changed:
            self._notify_changed("latest")
    def get_story_planning_state(self) -> dict[str, Any]:
        """Return a snapshot of full story planning state."""
        return dict(self.story_planning_state) if isinstance(self.story_planning_state, dict) else {}
    def set_story_planning_state(self, state: dict[str, Any]) -> None:
        """Persist full story planning state and notify canvas clients."""
        self.story_planning_state = normalize_character_models(state) if isinstance(state, dict) else {}
        if self._persist:
            self._persist()
        if self._notify_changed:
            self._notify_changed("latest")

    def set_player_character(self, player: Optional[PlayerCharacterState]) -> None:
        self.player_character = player

    def get_player_character(self) -> Optional[PlayerCharacterState]:
        return self.player_character

    def set_characters(self, characters: dict[str, CharacterState]) -> None:
        self.characters = dict(characters)

    def get_characters(self) -> dict[str, CharacterState]:
        return dict(self.characters)

    def get_present_characters(self) -> list[CharacterState]:
        return list(self.characters.values())

    def set_character_references(self, refs: list[str]) -> None:
        self.character_references = list(refs)

    def get_character_references(self) -> list[str]:
        if self.character_references:
            return list(self.character_references)
        refs: list[str] = []
        if self.player_character is not None and self.player_character.reference:
            clean_ref = str(self.player_character.reference).strip()
            if clean_ref and clean_ref not in refs:
                refs.append(clean_ref)
        for char in self.characters.values():
            if char.image_reference:
                clean_ref = str(char.image_reference).strip()
                if clean_ref and clean_ref not in refs:
                    refs.append(clean_ref)
        return refs
    def get_character_voice(self, speaker: str) -> str | None:
        return self.character_voice_assignments.get(speaker_key(speaker))
    def assign_character_voice(self, speaker: str, voice: str) -> None:
        self.character_voice_assignments[speaker_key(speaker)] = str(voice)
        if self._persist:
            self._persist()
    def update_character_voice_tags(self, voice_tags: Mapping[str, Any]) -> None:
        """Store character voice lookup tags internally."""
        if not isinstance(voice_tags, Mapping):
            return
        allowed = {"male": "male", "female": "female", "nonbinary": "nonbinary", "nb": "nonbinary"}
        for speaker, tags in voice_tags.items():
            key = speaker_key(speaker)
            if isinstance(tags, (list, tuple, set)):
                cleaned = [str(t).strip().lower().replace("-", "") for t in tags]
            elif isinstance(tags, str):
                cleaned = [str(tags).strip().lower().replace("-", "")]
            else:
                cleaned = []
            self.character_voice_tags[key] = [
                allowed[c] if c in allowed else c
                for c in cleaned
                if c in allowed or re.fullmatch(r"[a-z_]+=[^=]+", c)
            ]
        if self._persist:
            self._persist()

    def set_character_voice_tags(self, speaker: str, tags: Any) -> None:
        """Set voice lookup tags for a single character internally."""
        self.update_character_voice_tags({speaker: tags})

    def get_character_voice_tags(self, speaker: str) -> list[str]:
        key = speaker_key(speaker)
        if key in self.character_voice_tags and self.character_voice_tags[key]:
            return list(self.character_voice_tags[key])
        character = self._character(speaker)
        tags_raw = character.get("voice_tags") if character else None
        gender_raw = character.get("gender") if character else None
        raw_list: list[str] = []
        if type(tags_raw) in (list, tuple, set):
            raw_list.extend(str(tag).strip() for tag in tags_raw if str(tag).strip())
        elif type(tags_raw) is str and tags_raw.strip():
            raw_list.append(tags_raw.strip())
        has_gender_tag = any(
            t.lower().replace("-", "") in ("male", "female", "nonbinary", "nb") or t.lower().startswith("gender=")
            for t in raw_list
        )
        if not has_gender_tag and gender_raw:
            if type(gender_raw) in (list, tuple, set):
                raw_list.extend(str(g).strip() for g in gender_raw if str(g).strip())
            elif type(gender_raw) is str and gender_raw.strip():
                raw_list.insert(0, gender_raw.strip())
        candidates = [str(tag).strip().lower().replace("-", "") for tag in raw_list]
        allowed = {"male": "male", "female": "female", "nonbinary": "nonbinary", "nb": "nonbinary"}
        return [
            allowed[c] if c in allowed else c
            for c in candidates
            if c in allowed or re.fullmatch(r"[a-z_]+=[^=]+", c)
        ]
    def get_character_description(self, speaker: str) -> str:
        character = self._character(speaker)
        if character:
            return " ".join(str(character.get(key) or "") for key in ("name", "description", "personality", "motivation", "quirk")).strip()
        return speaker
    def _character(self, speaker: str) -> dict[str, object] | None:
        characters = self.story_planning_state.get("characters", [])
        normalized = speaker.strip().lower()
        if isinstance(characters, list):
            return next((character for character in characters if isinstance(character, dict) and str(character.get("name") or "").strip().lower() == normalized), None)
        return None

    def enable_scene_speech(
        self,
        provider: SpeechProvider | None = None,
        *,
        accent_augmentation: bool = True,
        gender_augmentation: bool = True,
        character_voicing: bool = True,
        narration_voicing: bool = False,
        narration_provider: SpeechProvider | None = None,
        narration_voice: str | None = None,
    ) -> None:
        if provider is None and narration_provider is None:
            raise TypeError("enable_scene_speech requires a SpeechProvider")
        self._accent_augmentation = bool(accent_augmentation)
        self._gender_augmentation = bool(gender_augmentation)
        self._character_voicing_enabled = bool(character_voicing)
        self._narration_voicing_enabled = bool(narration_voicing)
        self._speech_provider = provider
        self._narration_speech_provider = narration_provider or provider
        self._narration_voice = narration_voice.strip() if narration_voice else None
        self._scene_speech_enabled = True

    def enable_scene_sound_effects(
        self,
        provider: SoundEffectsProvider,
        decision_provider: DecisionProvider,
        *,
        sound_effects_catalog: SoundEffectsCatalog | None = None,
        duration_seconds: float = DEFAULT_SCENE_SOUND_EFFECT_DURATION_SECONDS,
    ) -> None:
        """Enable decision-gated sound effect synthesis for Adventure Mode scenes."""
        if provider is None:
            raise ValueError("enable_scene_sound_effects requires a SoundEffectsProvider.")
        if decision_provider is None:
            raise ValueError("enable_scene_sound_effects requires a DecisionProvider.")
        if not math.isfinite(duration_seconds) or duration_seconds <= 0:
            raise ValueError("Sound effects duration must be positive and finite.")
        self._sound_effects_provider = provider
        self._sound_effects_decision_provider = decision_provider
        self._sound_effects_catalog = sound_effects_catalog
        self._sound_effects_duration_seconds = float(duration_seconds)
        self._scene_sound_effects_enabled = True

    @property
    def scene_sound_effects_enabled(self) -> bool:
        """Whether Adventure Mode scene sound effects are enabled."""
        return self._scene_sound_effects_enabled

    @property
    def character_voicing_enabled(self) -> bool:
        """Whether character dialogue lines are synthesized."""
        return self._character_voicing_enabled

    @property
    def narration_voicing_enabled(self) -> bool:
        """Whether scene narration is synthesized alongside dialogue."""
        return self._narration_voicing_enabled

    @property
    def speech_provider(self) -> SpeechProvider | None:
        """The provider used for character dialogue voices."""
        return self._speech_provider

    @property
    def narration_speech_provider(self) -> SpeechProvider | None:
        """The provider used for scene narration voices."""
        return self._narration_speech_provider

    def cancel(self) -> int:
        """Invalidates any pending or in-flight scene synthesis."""
        with self._speech_lock:
            self._active_speech_generation += 1
            return self._active_speech_generation

    def dispatch(
        self,
        dialogue: list[dict[str, str]],
        *,
        scene_narration: str = "",
        sound_effect: str | None = None,
    ) -> int:
        logger.debug("[StoryState] Dispatching scene speech for generation %d", self._active_speech_generation)
        with self._speech_lock:
            self._active_speech_generation += 1
            generation = self._active_speech_generation

        narration_line: dict[str, str] | None = None
        has_narr_provider = bool(
            self._narration_speech_provider is not None or self._speech_provider is not None
        )
        if self._scene_speech_enabled and self._narration_voicing_enabled and scene_narration.strip() and has_narr_provider:
            narration_line = {
                "speaker": "Narrator",
                "text": scene_narration.strip(),
                "kind": "narration",
                "voice": self._voice_for("Narrator"),
            }
        dialogue_lines: list[dict[str, str]] = []
        if self._scene_speech_enabled and self._character_voicing_enabled and self._speech_provider is not None:
            for line in dialogue:
                if line.get("kind") != "thought" and str(line.get("text") or "").strip():
                    dialogue_lines.append({
                        **line,
                        "voice": self._voice_for(str(line.get("speaker") or "Narrator")),
                    })
        sfx_cue: str | None = None
        if (
            self._scene_sound_effects_enabled
            and sound_effect is not None
            and sound_effect.strip()
            and self._sound_effects_provider is not None
            and self._sound_effects_decision_provider is not None
        ):
            sfx_cue = sound_effect.strip()

        if narration_line is not None or dialogue_lines or sfx_cue is not None:
            self._get_executor().submit(
                self._synthesize_scene_audio,
                narration_line,
                dialogue_lines,
                generation,
                scene_narration.strip(),
                list(dialogue),
                sfx_cue,
            )
        return generation
    def _voice_for(self, speaker: str) -> str:
        key = speaker_key(speaker)
        if key == "narrator" and self._narration_voice:
            return self._narration_voice
        existing = self.character_voice_assignments.get(key)
        if existing:
            return existing

        is_narrator = bool(key == "narrator" or speaker.strip().lower() == "narrator")
        provider = (
            self._narration_speech_provider
            if is_narrator and self._narration_speech_provider is not None
            else self._speech_provider
        )

        tags = self.get_character_voice_tags(speaker)
        used = set(self.character_voice_assignments.values())
        if provider is not None:
            voice = provider.select_voice({
                "voice_tags": tags,
                "description": self.get_character_description(speaker),
            }, exclude=used)
        else:
            voice = "default"

        self.character_voice_assignments[key] = voice
        if self._persist:
            self._persist()
        logger.info("[StoryState] Assigned %s to %s", voice, speaker)
        return voice
    def _synthesize_line(
        self,
        line: dict[str, str],
        generation: int,
    ) -> tuple[dict[str, str], SpeechSynthesisResult | None]:
        with self._speech_lock:
            if generation != self._active_speech_generation:
                return line, None
        speaker = str(line.get("speaker") or "Narrator").strip()[:80] or "Narrator"
        key = speaker_key(speaker)
        is_narrator = bool(key == "narrator" or line.get("kind") == "narration")
        provider = (
            self._narration_speech_provider
            if is_narrator and self._narration_speech_provider is not None
            else self._speech_provider
        )
        try:
            voice = str(line["voice"])
            if provider is None:
                return line, None
            result = provider.synthesize(SpeechSynthesisRequest(
                text=str(line["text"]),
                voice=voice,
                voice_tags=tuple(self.get_character_voice_tags(speaker)),
                voice_instruction=str(line.get("voice_instruction") or "").strip() or None,
                accent_augmentation=self._accent_augmentation,
                gender_augmentation=self._gender_augmentation,
            ))
            with self._speech_lock:
                if generation != self._active_speech_generation:
                    logger.debug(
                        "[StoryState] Discarding stale audio (gen %d != current %d)",
                        generation,
                        self._active_speech_generation,
                    )
                    return line, None
            return line, result
        except (SpeechProviderError, OSError, ValueError) as exc:
            logger.warning("[StoryState] Failed to synthesize dialogue for %s: %s", speaker, exc)
            return line, None

    def _publish_line_audio(
        self,
        line: dict[str, str],
        result: SpeechSynthesisResult,
        generation: int,
    ) -> None:
        logger.debug("[StoryState] Publishing line audio for line %s", line)
        with self._speech_lock:
            if generation != self._active_speech_generation:
                logger.debug(
                    "[StoryState] Discarding stale audio (gen %d != current %d)",
                    generation,
                    self._active_speech_generation,
                )
                return
        speaker = str(line.get("speaker") or "Narrator").strip()[:80] or "Narrator"
        voice = str(line["voice"])
        audio_b64 = base64.b64encode(result.audio_bytes).decode("ascii")
        mime = result.mime_type or "audio/mpeg"
        audio_url = f"data:{mime};base64,{audio_b64}"

        if callable(self.publish_audio_fn):
            self.publish_audio_fn({
                "type": "scene_speech_ready",
                "speaker": speaker,
                "voice": voice,
                "audio_url": audio_url,
                "mime_type": result.mime_type,
                "speech_generation": generation,
            })

    def _decide_sound_effect(
        self,
        cue: str,
        scene_narration: str,
        scene_dialogue: list[dict[str, str]],
    ) -> tuple[bool, Literal["before_dialogue", "after_dialogue"]]:
        decision_provider = self._sound_effects_decision_provider
        if decision_provider is None:
            return False, "after_dialogue"

        spoken_lines = [
            f"- {str(line.get('speaker') or 'Narrator')}: {str(line.get('text') or '').strip()}"
            for line in scene_dialogue
            if str(line.get("text") or "").strip() and line.get("kind") != "thought"
        ]
        input_parts = [
            f"Proposed Sound Effect Cue: {cue}",
            f"Scene Narration:\n{scene_narration}" if scene_narration else "Scene Narration:\n(None)",
            "Character Dialogue:\n" + ("\n".join(spoken_lines) if spoken_lines else "(None)"),
        ]
        questions: list[DecisionQuestion] = [
            PredicateQuestion(
                name="use_sound_effect",
                instructions=(
                    "Is it genuinely worthwhile to generate and play this sound effect for the scene? "
                    "Return true when the cue represents a distinct, impactful, dramatic, or atmospheric "
                    "audible event that enhances the moment; return false for mundane, redundant, or "
                    "low-impact cues that would distract or add unnecessary delay."
                ),
            ),
        ]
        if spoken_lines:
            questions.append(
                ChoiceQuestion(
                    name="sound_effect_placement",
                    instructions=(
                        "Narration plays first. Should this sound effect play before the character "
                        "dialogue ('before_dialogue', e.g. an event happens during or right after "
                        "narration and characters react) or after the character dialogue "
                        "('after_dialogue', e.g. characters speak and the sound punctuates or "
                        "follows their lines)?"
                    ),
                    choices=("before_dialogue", "after_dialogue"),
                )
            )

        decision = decision_provider.decide(
            DecisionRequest(input_text="\n\n".join(input_parts), questions=tuple(questions))
        )
        should_use = decision.get_predicate("use_sound_effect").passed()
        placement: Literal["before_dialogue", "after_dialogue"] = "after_dialogue"
        if spoken_lines:
            raw_choice = decision.get_choice("sound_effect_placement").choice
            if raw_choice == "before_dialogue":
                placement = "before_dialogue"
        return should_use, placement

    def _synthesize_sound_effect(
        self,
        cue: str,
        scene_narration: str,
        scene_dialogue: list[dict[str, str]],
        generation: int,
    ) -> tuple[SceneSoundEffectClip | None, Literal["before_dialogue", "after_dialogue"]]:
        with self._speech_lock:
            if generation != self._active_speech_generation:
                return None, "after_dialogue"
        provider = self._sound_effects_provider
        if provider is None or self._sound_effects_decision_provider is None:
            return None, "after_dialogue"
        try:
            should_use, placement = self._decide_sound_effect(cue, scene_narration, scene_dialogue)
            if not should_use:
                logger.debug("[StoryState] Decision provider skipped sound effect cue=%r", cue)
                return None, placement
            with self._speech_lock:
                if generation != self._active_speech_generation:
                    return None, placement

            if self._sound_effects_catalog is not None:
                match = self._sound_effects_catalog.find_match(cue)
                if match is not None:
                    audio_bytes = match["path"].read_bytes()
                    mime_type = _SOUND_EFFECT_MIME_BY_EXTENSION.get(
                        match["path"].suffix.lower(),
                        "audio/mpeg",
                    )
                    with self._speech_lock:
                        if generation != self._active_speech_generation:
                            return None, placement
                    return SceneSoundEffectClip(cue=cue, audio_bytes=audio_bytes, mime_type=mime_type), placement

            result = provider.generate(
                SoundEffectsGenerationRequest(
                    prompt=cue,
                    duration_seconds=self._sound_effects_duration_seconds,
                    loop=False,
                )
            )
            with self._speech_lock:
                if generation != self._active_speech_generation:
                    return None, placement

            extension = _SOUND_EFFECT_EXTENSION_BY_MIME.get(
                result.mime_type.split(";")[0].strip().lower(),
            )
            if self._sound_effects_catalog is not None and extension is not None:
                with tempfile.TemporaryDirectory(prefix="narratron-sfx-") as tmpdir:
                    tmp_path = Path(tmpdir) / f"sfx.{extension}"
                    tmp_path.write_bytes(result.audio_bytes)
                    self._sound_effects_catalog.add(
                        tmp_path,
                        cue,
                        result.provider,
                        result.model,
                    )
            return SceneSoundEffectClip(
                cue=cue,
                audio_bytes=result.audio_bytes,
                mime_type=result.mime_type,
            ), placement
        except (SoundEffectsProviderError, DecisionProviderError, OSError, ValueError) as exc:
            logger.warning("[StoryState] Failed to synthesize scene sound effect %r: %s", cue, exc)
            return None, "after_dialogue"

    def _publish_sound_effect_audio(
        self,
        clip: SceneSoundEffectClip,
        generation: int,
    ) -> None:
        logger.debug("[StoryState] Publishing scene sound effect audio for cue=%r", clip.cue)
        with self._speech_lock:
            if generation != self._active_speech_generation:
                logger.debug(
                    "[StoryState] Discarding stale sound effect audio (gen %d != current %d)",
                    generation,
                    self._active_speech_generation,
                )
                return
        audio_b64 = base64.b64encode(clip.audio_bytes).decode("ascii")
        mime = clip.mime_type or "audio/mpeg"
        audio_url = f"data:{mime};base64,{audio_b64}"

        if callable(self.publish_audio_fn):
            self.publish_audio_fn({
                "type": "scene_speech_ready",
                "kind": "sound_effect",
                "speaker": "Sound Effect",
                "voice": "",
                "sound_effect": clip.cue,
                "audio_url": audio_url,
                "mime_type": mime,
                "speech_generation": generation,
            })
        if self.on_sound_effect_used is not None:
            self.on_sound_effect_used(clip.cue)

    def _synthesize_scene_audio(
        self,
        narration_line: dict[str, str] | None,
        dialogue_lines: list[dict[str, str]],
        generation: int,
        scene_narration: str,
        scene_dialogue: list[dict[str, str]],
        sound_effect: str | None,
    ) -> None:
        logger.debug("[StoryState] Dispatching scene audio for generation %d", generation)
        with self._speech_lock:
            if generation != self._active_speech_generation:
                logger.debug(
                    "[StoryState] Aborting stale synthesis (gen %d != current %d)",
                    generation,
                    self._active_speech_generation,
                )
                return

        has_narration = narration_line is not None
        has_sfx = bool(
            sound_effect is not None
            and self._scene_sound_effects_enabled
            and self._sound_effects_provider is not None
            and self._sound_effects_decision_provider is not None
        )
        total_tasks = (1 if has_narration else 0) + len(dialogue_lines) + (1 if has_sfx else 0)
        if total_tasks == 0:
            return

        narration_result: tuple[dict[str, str], SpeechSynthesisResult] | None = None
        dialogue_results: list[tuple[dict[str, str], SpeechSynthesisResult]] = []
        sfx_clip: SceneSoundEffectClip | None = None
        sfx_placement: Literal["before_dialogue", "after_dialogue"] = "after_dialogue"

        if total_tasks == 1:
            if narration_line is not None:
                line, result = self._synthesize_line(narration_line, generation)
                if result is not None:
                    narration_result = (line, result)
            elif dialogue_lines:
                line, result = self._synthesize_line(dialogue_lines[0], generation)
                if result is not None:
                    dialogue_results.append((line, result))
            elif has_sfx and sound_effect is not None:
                sfx_clip, sfx_placement = self._synthesize_sound_effect(
                    sound_effect, scene_narration, scene_dialogue, generation,
                )
        else:
            worker_count = min(total_tasks, MAX_PARALLEL_SCENE_SPEECH + 1)
            with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="scene-speech-line") as pool:
                narration_future: Future[tuple[dict[str, str], SpeechSynthesisResult | None]] | None = (
                    pool.submit(self._synthesize_line, narration_line, generation)
                    if narration_line is not None
                    else None
                )
                dialogue_futures: list[Future[tuple[dict[str, str], SpeechSynthesisResult | None]]] = [
                    pool.submit(self._synthesize_line, line, generation) for line in dialogue_lines
                ]
                sfx_future: Future[tuple[SceneSoundEffectClip | None, Literal["before_dialogue", "after_dialogue"]]] | None = (
                    pool.submit(
                        self._synthesize_sound_effect,
                        sound_effect,
                        scene_narration,
                        scene_dialogue,
                        generation,
                    )
                    if has_sfx and sound_effect is not None
                    else None
                )

                if narration_future is not None:
                    with self._speech_lock:
                        if generation != self._active_speech_generation:
                            return
                    try:
                        line, result = narration_future.result()
                        if result is not None:
                            narration_result = (line, result)
                    except Exception as exc:
                        logger.warning("[StoryState] Narration synthesis future failed: %s", exc)

                for future in dialogue_futures:
                    with self._speech_lock:
                        if generation != self._active_speech_generation:
                            return
                    try:
                        line, result = future.result()
                        if result is not None:
                            dialogue_results.append((line, result))
                    except Exception as exc:
                        logger.warning("[StoryState] Line synthesis future failed: %s", exc)

                if sfx_future is not None:
                    with self._speech_lock:
                        if generation != self._active_speech_generation:
                            return
                    try:
                        sfx_clip, sfx_placement = sfx_future.result()
                    except Exception as exc:
                        logger.warning("[StoryState] Sound effect synthesis future failed: %s", exc)

        with self._speech_lock:
            if generation != self._active_speech_generation:
                logger.debug(
                    "[StoryState] Aborting stale synthesis (gen %d != current %d)",
                    generation,
                    self._active_speech_generation,
                )
                return

        if narration_result is not None:
            self._publish_line_audio(narration_result[0], narration_result[1], generation)
        if sfx_clip is not None and sfx_placement == "before_dialogue":
            self._publish_sound_effect_audio(sfx_clip, generation)
            for line, result in dialogue_results:
                self._publish_line_audio(line, result, generation)
        else:
            for line, result in dialogue_results:
                self._publish_line_audio(line, result, generation)
            if sfx_clip is not None:
                self._publish_sound_effect_audio(sfx_clip, generation)

    def _synthesize_scene_speech(self, dialogue: list[dict[str, str]], generation: int) -> None:
        narration_line = dialogue[0] if dialogue and dialogue[0].get("kind") == "narration" else None
        dialogue_lines = dialogue[1:] if narration_line is not None else dialogue
        self._synthesize_scene_audio(narration_line, dialogue_lines, generation, "", dialogue_lines, None)
    @property
    def _scene_speech(self) -> Any:
        return self if self._scene_speech_enabled and self._speech_provider else None
    def _get_executor(self) -> ThreadPoolExecutor:
        if self._speech_executor is None:
            self._speech_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scene-speech")
        return self._speech_executor
    @property
    def _executor(self) -> ThreadPoolExecutor:
        return self._get_executor()
    @property
    def _lock(self) -> threading.Lock:
        return self._speech_lock
    @property
    def _generation(self) -> int:
        return self._active_speech_generation
    @_generation.setter
    def _generation(self, value: int) -> None:
        self._active_speech_generation = value
    @property
    def assignments(self) -> dict[str, str]:
        return self.character_voice_assignments
    @assignments.setter
    def assignments(self, value: dict[str, str]) -> None:
        self.character_voice_assignments = value
