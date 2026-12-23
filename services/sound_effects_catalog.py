"""Private catalog for reusing generated sound effects without exposing theater assets."""

from __future__ import annotations

import json
import logging
import math
import re
import shutil
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import NotRequired, Protocol, TypedDict

from absl import flags
from pydantic import JsonValue

from providers import (
    ChoiceQuestion,
    DecisionProvider,
    DecisionProviderError,
    DecisionRequest,
    PredicateQuestion,
    ScoreQuestion,
    TextResponseProvider,
    TextResponseProviderError,
    TextResponseRequest,
    get_configured_decision_provider,
    get_text_response_provider,
)

logger = logging.getLogger(__name__)
_TOKEN_RE = re.compile(r"[a-z0-9]+")

PROJECT_ROOT = Path(__file__).resolve().parent.parent

if "testing_use_local" not in flags.FLAGS:
    flags.DEFINE_boolean(
        "testing_use_local",
        False,
        "Use local resources (database, adventures, theater repository) for testing and development.",
    )

FLAGS = flags.FLAGS


class SoundEffectsCatalogEntry(TypedDict):
    """Metadata returned when a sound effect clip is added to the catalog."""

    id: str
    filename: str
    prompt: str
    provider: str
    model: str


class SoundEffectsCatalogCandidate(TypedDict):
    """Candidate clip nominated by BM25/TF-IDF catalog retrieval."""

    id: str
    filename: str
    prompt: str
    bm25_score: NotRequired[float]


class SoundEffectsCatalogMatch(TypedDict):
    """Approved catalog match ready to be reused from disk."""

    id: str
    filename: str
    prompt: str
    score: float
    path: Path
    bm25_score: NotRequired[float]


class SoundEffectsCatalogSectionConfig(TypedDict, total=False):
    """Optional ``sound_effects`` configuration keys for catalog initialization."""

    catalog_match_threshold: float
    catalog_candidate_count: int
    catalog_reranker_provider: str
    catalog_reranker_model: str


class SoundEffectsCatalogAppConfig(TypedDict, total=False):
    """Top-level configuration mapping accepted by :meth:`SoundEffectsCatalog.from_config`."""

    sound_effects: SoundEffectsCatalogSectionConfig
    decisions: Mapping[str, JsonValue]


class SoundEffectsCatalogStore(Protocol):
    """Persistent index contract implemented by ``DatabaseManager``."""

    def add_sound_effects_catalog_clip(
        self,
        clip_id: str,
        artifact_filename: str,
        prompt: str,
        provider: str,
        model: str,
        term_frequencies: Mapping[str, int],
    ) -> None: ...

    def find_sound_effects_catalog_candidates(
        self,
        term_frequencies: Mapping[str, int],
        limit: int = 5,
    ) -> Sequence[SoundEffectsCatalogCandidate]: ...


RerankerFn = Callable[[str, Sequence[SoundEffectsCatalogCandidate]], tuple[str, float] | None]


def get_sound_effects_catalog_root() -> Path:
    """Return the sound effects catalog root for the selected runtime environment."""
    if "testing_use_local" in FLAGS and FLAGS["testing_use_local"].value:
        return PROJECT_ROOT / "sound_effects_catalog"
    return Path("/mnt/storage/sound_effects_catalog")


def ensure_sound_effects_catalog_root() -> Path:
    """Return and create the selected sound effects catalog root."""
    catalog_root = get_sound_effects_catalog_root().resolve()
    catalog_root.mkdir(parents=True, exist_ok=True)
    return catalog_root


get_sound_effects_catalog_dir = get_sound_effects_catalog_root
ensure_sound_effects_catalog_dir = ensure_sound_effects_catalog_root


class SoundEffectsCatalog:
    """Use TF-IDF/BM25 to nominate sound effects and an LLM/decision provider to approve matches."""

    def __init__(
        self,
        database_manager: SoundEffectsCatalogStore,
        directory: Path | None = None,
        match_threshold: float = 0.86,
        candidate_count: int = 5,
        reranker_provider: TextResponseProvider | None = None,
        reranker: RerankerFn | None = None,
        decision_provider: DecisionProvider | None = None,
    ) -> None:
        if not math.isfinite(match_threshold) or not (0.0 <= match_threshold <= 1.0):
            raise ValueError("match_threshold must be a finite number between 0.0 and 1.0.")
        if candidate_count < 1:
            raise ValueError("candidate_count must be at least 1.")

        self.directory = Path(directory) if directory is not None else get_sound_effects_catalog_root()
        self.database_manager = database_manager
        self.match_threshold = float(match_threshold)
        self.candidate_count = int(candidate_count)
        self.reranker_provider = reranker_provider
        self._reranker = reranker
        self._decision_provider = decision_provider
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.warning("[SoundEffectsCatalog] Could not create directory: %s", self.directory)

    @property
    def decision_provider(self) -> DecisionProvider | None:
        return self._decision_provider

    @classmethod
    def from_config(
        cls,
        database_manager: SoundEffectsCatalogStore,
        config: SoundEffectsCatalogAppConfig | None = None,
        directory: Path | None = None,
        decision_provider: DecisionProvider | None = None,
    ) -> SoundEffectsCatalog:
        sfx_config: SoundEffectsCatalogSectionConfig = (config or {}).get("sound_effects", {})
        reranker_provider: TextResponseProvider | None = None
        try:
            reranker_provider = get_text_response_provider(
                str(sfx_config.get("catalog_reranker_provider", "gemini-2-5")),
                {"model": str(sfx_config.get("catalog_reranker_model", "gemini-2.5-flash-lite"))},
            )
        except TextResponseProviderError as exc:
            logger.warning("[SoundEffectsCatalog] Could not initialize reranker provider: %s", exc)

        resolved_decision_provider = decision_provider
        if resolved_decision_provider is None:
            try:
                resolved_decision_provider = get_configured_decision_provider(config or {})
            except DecisionProviderError as exc:
                logger.warning("[SoundEffectsCatalog] Could not initialize decision provider: %s", exc)

        return cls(
            directory=directory or get_sound_effects_catalog_root(),
            database_manager=database_manager,
            match_threshold=float(sfx_config.get("catalog_match_threshold", 0.86)),
            candidate_count=int(sfx_config.get("catalog_candidate_count", 5)),
            reranker_provider=reranker_provider,
            decision_provider=resolved_decision_provider,
        )

    def find_match(self, prompt: str) -> SoundEffectsCatalogMatch | None:
        query_terms = Counter(self._tokens(prompt))
        if not query_terms:
            logger.debug("[SoundEffectsCatalog] Search skipped: prompt produced no searchable terms.")
            return None
        try:
            raw_candidates = self.database_manager.find_sound_effects_catalog_candidates(
                query_terms, self.candidate_count
            )
            candidates = [
                entry
                for entry in raw_candidates
                if (self.directory / str(entry.get("filename", ""))).is_file()
            ]
        except Exception as exc:
            # Catalog lookup is an optimization, never a reason to block a
            # requested sound effect generation when Cloud SQL is unavailable.
            logger.warning("[SoundEffectsCatalog] Search unavailable: %s", exc)
            return None
        if not candidates:
            logger.debug(
                "[SoundEffectsCatalog] Search returned no playable candidates (terms=%d).",
                len(query_terms),
            )
            return None
        logger.debug(
            "[SoundEffectsCatalog] Search selected %d BM25 candidates (terms=%d).",
            len(candidates),
            len(query_terms),
        )
        approved = self._rerank(prompt, candidates)
        if approved is None:
            logger.debug("[SoundEffectsCatalog] Reranker returned no approved candidate.")
            return None
        candidate_id, score = approved
        if score < self.match_threshold:
            logger.debug(
                "[SoundEffectsCatalog] Reranker rejected candidate id=%s score=%.2f below threshold=%.2f.",
                candidate_id,
                score,
                self.match_threshold,
            )
            return None
        selected = next((entry for entry in candidates if entry["id"] == candidate_id), None)
        if selected is None:
            logger.warning(
                "[SoundEffectsCatalog] Reranker returned unknown candidate id=%s.",
                candidate_id,
            )
            return None
        logger.debug(
            "[SoundEffectsCatalog] Reranker approved candidate id=%s score=%.2f.",
            candidate_id,
            score,
        )
        match: SoundEffectsCatalogMatch = {
            "id": selected["id"],
            "filename": selected["filename"],
            "prompt": selected["prompt"],
            "score": score,
            "path": self.directory / selected["filename"],
        }
        if "bm25_score" in selected:
            match["bm25_score"] = selected["bm25_score"]
        return match

    def add(
        self,
        source_path: Path,
        prompt: str,
        provider: str,
        model: str,
    ) -> SoundEffectsCatalogEntry:
        if not prompt.strip():
            raise ValueError("Sound effect catalog prompt cannot be empty.")
        if not provider.strip():
            raise ValueError("Sound effect catalog provider cannot be empty.")
        if not model.strip():
            raise ValueError("Sound effect catalog model cannot be empty.")
        if not source_path.is_file():
            raise FileNotFoundError(f"Sound effect source file does not exist: {source_path}")

        extension = source_path.suffix.lower() or ".mp3"
        entry: SoundEffectsCatalogEntry = {
            "id": uuid.uuid4().hex,
            "filename": f"{uuid.uuid4().hex}{extension}",
            "prompt": prompt,
            "provider": provider,
            "model": model,
        }
        self.directory.mkdir(parents=True, exist_ok=True)
        # GCS FUSE can reject metadata updates after the audio has been written.
        shutil.copyfile(source_path, self.directory / entry["filename"])
        self.database_manager.add_sound_effects_catalog_clip(
            entry["id"],
            entry["filename"],
            prompt,
            provider,
            model,
            Counter(self._tokens(prompt)),
        )
        logger.debug(
            "[SoundEffectsCatalog] Indexed clip id=%s provider=%s model=%s.",
            entry["id"],
            provider,
            model,
        )
        return entry

    def _rerank(
        self,
        prompt: str,
        candidates: Sequence[SoundEffectsCatalogCandidate],
    ) -> tuple[str, float] | None:
        if self._decision_provider is not None:
            choices = tuple(str(entry["id"]) for entry in candidates) + ("none",)
            questions = (
                ChoiceQuestion(
                    name="best_candidate",
                    instructions=(
                        "Select the single catalog candidate ID that best serves the requested "
                        "sound effect, or 'none' if none fit."
                    ),
                    choices=choices,
                ),
                ScoreQuestion(
                    name="sound_effect_fit",
                    instructions=(
                        "Rate how closely the best candidate matches the requested sound event, "
                        "acoustic character, and intensity."
                    ),
                    levels=("unrelated", "weak", "acceptable", "strong", "exact_match"),
                    level_descriptions={
                        "unrelated": "Different sound source, environment, or acoustic event.",
                        "weak": "Shares only superficial keywords or vague category.",
                        "acceptable": "Usable fallback sound but noticeably different texture or impact.",
                        "strong": "Matches the sound source, character, and intensity closely.",
                        "exact_match": "Indistinguishable fit for the requested sound effect cue.",
                    },
                ),
                PredicateQuestion(
                    name="reuse_recommended",
                    instructions=(
                        "Does the best candidate fit well enough to play immediately instead of "
                        "paying to generate a new sound effect?"
                    ),
                ),
            )
            candidate_lines = "\n".join(
                f"- {candidate['id']}: {candidate.get('prompt', '')}" for candidate in candidates
            )
            input_text = (
                f"Requested Sound Effect Prompt: {prompt}\n\n"
                f"Catalog Candidates:\n{candidate_lines}"
            )
            request = DecisionRequest(input_text=input_text, questions=questions)
            result = self._decision_provider.decide(request)
            cand = result.get_choice("best_candidate")
            fit = result.get_score("sound_effect_fit")
            reuse = result.get_predicate("reuse_recommended")
            if cand.choice == "none":
                return None
            if not reuse.passed(0.80):
                return None
            normalized_score = round(fit.score / 4.0, 4)
            if fit.score < 3.0 and normalized_score >= self.match_threshold:
                return None
            return cand.choice, normalized_score

        if self._reranker is not None:
            return self._reranker(prompt, candidates)

        if self.reranker_provider is None:
            logger.debug(
                "[SoundEffectsCatalog] Reranking skipped: no text response provider is configured."
            )
            return None

        candidate_data = [
            {"id": entry["id"], "prompt": entry.get("prompt", "")} for entry in candidates
        ]
        instruction = (
            "Choose the one candidate that would genuinely serve the requested sound effect cue. "
            "Score semantic and acoustic fit from 0 to 1; do not select a merely related sound. "
            'Return only JSON: {"id": "candidate id or empty", "score": number}.'
        )
        try:
            response = self.reranker_provider.generate(
                TextResponseRequest(
                    prompt=(
                        f"Requested prompt:\n{prompt}\n\n"
                        f"Candidates:\n{json.dumps(candidate_data)}"
                    ),
                    system_instruction=instruction,
                    temperature=0,
                    max_output_tokens=100,
                )
            )
            cleaned_text = (
                response.text.strip().removeprefix("```json").removesuffix("```").strip()
            )
            data = json.loads(cleaned_text)
            raw_score = float(data.get("score", -1))
            if not math.isfinite(raw_score):
                return None
            return str(data.get("id", "")), max(0.0, min(1.0, raw_score))
        except (TextResponseProviderError, json.JSONDecodeError, ValueError, TypeError, AttributeError) as exc:
            logger.warning("[SoundEffectsCatalog] Reranker unavailable or malformed: %s", exc)
            return None

    @staticmethod
    def _tokens(text: str) -> list[str]:
        return _TOKEN_RE.findall(text.lower())
