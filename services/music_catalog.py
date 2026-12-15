"""Private catalog for reusing generated music without exposing theater assets."""

from __future__ import annotations

import logging
import re
import shutil
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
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
    get_decision_provider,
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


class MusicCatalogEntry(TypedDict):
    """Metadata returned when a music track is added to the catalog."""

    id: str
    filename: str
    prompt: str
    provider: str
    model: str


class MusicCatalogCandidate(TypedDict):
    """Candidate track nominated by BM25/TF-IDF catalog retrieval."""

    id: str
    filename: str
    prompt: str
    bm25_score: NotRequired[float]


class MusicCatalogMatch(TypedDict):
    """Approved catalog match ready to be reused from disk."""

    id: str
    filename: str
    prompt: str
    score: float
    path: Path
    bm25_score: NotRequired[float]


class MusicCatalogSectionConfig(TypedDict, total=False):
    """Optional ``music`` configuration keys for catalog initialization."""

    catalog_match_threshold: float
    catalog_candidate_count: int
    decision_provider: str
    decision_model: str


class MusicCatalogAppConfig(TypedDict, total=False):
    """Top-level configuration mapping accepted by :meth:`MusicCatalog.from_config`."""

    music: MusicCatalogSectionConfig


class MusicCatalogStore(Protocol):
    """Persistent index contract implemented by ``DatabaseManager``."""

    def add_music_catalog_track(
        self,
        track_id: str,
        artifact_filename: str,
        prompt: str,
        provider: str,
        model: str,
        term_frequencies: Mapping[str, int],
    ) -> None: ...

    def find_music_catalog_candidates(
        self,
        term_frequencies: Mapping[str, int],
        limit: int = 5,
    ) -> Sequence[MusicCatalogCandidate]: ...


def get_music_catalog_root() -> Path:
    """Return the music catalog root for the selected runtime environment."""
    if "testing_use_local" in FLAGS and FLAGS["testing_use_local"].value:
        return PROJECT_ROOT / "music_catalog"
    return Path("/mnt/storage/music_catalog")


def ensure_music_catalog_root() -> Path:
    """Return and create the selected music catalog root."""
    catalog_root = get_music_catalog_root().resolve()
    catalog_root.mkdir(parents=True, exist_ok=True)
    return catalog_root


get_music_catalog_dir = get_music_catalog_root
ensure_music_catalog_dir = ensure_music_catalog_root


class MusicCatalog:
    """Use TF-IDF to nominate tracks and a decision model to approve the final match."""

    def __init__(
        self,
        database_manager: MusicCatalogStore,
        directory: Path | None = None,
        match_threshold: float = 0.86,
        candidate_count: int = 5,
        decision_provider: DecisionProvider | None = None,
    ) -> None:
        self.directory = Path(directory) if directory is not None else get_music_catalog_root()
        self.database_manager = database_manager
        self.match_threshold = max(0.0, min(1.0, float(match_threshold)))
        self.candidate_count = max(1, int(candidate_count))
        self._decision_provider = decision_provider
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            logger.warning("[MusicCatalog] Could not create directory: %s", self.directory)

    @property
    def decision_provider(self) -> DecisionProvider | None:
        return self._decision_provider

    @classmethod
    def from_config(
        cls,
        database_manager: MusicCatalogStore,
        config: MusicCatalogAppConfig | None = None,
        directory: Path | None = None,
        decision_provider: DecisionProvider | None = None,
    ) -> MusicCatalog:
        music_config: MusicCatalogSectionConfig = (config or {}).get("music", {})
        resolved_decision_provider = decision_provider
        if resolved_decision_provider is None:
            provider_id = str(music_config.get("decision_provider") or "openai-decisions").strip()
            model = str(music_config.get("decision_model") or "").strip()
            options: dict[str, JsonValue] | None = {"model": model} if model else None
            try:
                resolved_decision_provider = get_decision_provider(provider_id, options=options)
            except DecisionProviderError as exc:
                logger.warning("[MusicCatalog] Could not initialize decision provider: %s", exc)

        return cls(
            directory=directory or get_music_catalog_root(),
            database_manager=database_manager,
            match_threshold=float(music_config.get("catalog_match_threshold", 0.86)),
            candidate_count=int(music_config.get("catalog_candidate_count", 5)),
            decision_provider=resolved_decision_provider,
        )

    def find_match(self, prompt: str) -> MusicCatalogMatch | None:
        query_terms = Counter(self._tokens(prompt))
        if not query_terms:
            logger.debug("[MusicCatalog] Search skipped: prompt produced no searchable terms.")
            return None
        try:
            candidates = [
                entry
                for entry in self.database_manager.find_music_catalog_candidates(
                    query_terms, self.candidate_count
                )
                if (self.directory / str(entry.get("filename", ""))).is_file()
            ]
        except Exception as exc:
            # Catalog lookup is an optimization, never a reason to block a
            # requested music generation when Cloud SQL is unavailable.
            logger.warning("[MusicCatalog] Search unavailable: %s", exc)
            return None
        if not candidates:
            logger.debug("[MusicCatalog] Search returned no playable candidates (terms=%d).", len(query_terms))
            return None
        logger.debug("[MusicCatalog] Search selected %d BM25 candidates (terms=%d).", len(candidates), len(query_terms))
        approved = self._rerank(prompt, candidates)
        if not approved:
            logger.debug("[MusicCatalog] Reranker returned no approved candidate.")
            return None
        candidate_id, score = approved
        if score < self.match_threshold:
            logger.debug(
                "[MusicCatalog] Reranker rejected candidate id=%s score=%.2f below threshold=%.2f.",
                candidate_id, score, self.match_threshold,
            )
            return None
        selected = next((entry for entry in candidates if entry["id"] == candidate_id), None)
        if not selected:
            logger.warning("[MusicCatalog] Reranker returned unknown candidate id=%s.", candidate_id)
            return None
        logger.debug("[MusicCatalog] Reranker approved candidate id=%s score=%.2f.", candidate_id, score)
        match: MusicCatalogMatch = {
            "id": selected["id"],
            "filename": selected["filename"],
            "prompt": selected["prompt"],
            "score": score,
            "path": self.directory / selected["filename"],
        }
        if "bm25_score" in selected:
            match["bm25_score"] = selected["bm25_score"]
        return match

    def add(self, source_path: Path, prompt: str, provider: str, model: str) -> MusicCatalogEntry:
        extension = source_path.suffix.lower() or ".mp3"
        entry: MusicCatalogEntry = {
            "id": uuid.uuid4().hex,
            "filename": f"{uuid.uuid4().hex}{extension}",
            "prompt": prompt,
            "provider": provider,
            "model": model,
        }
        self.directory.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_path, self.directory / entry["filename"])
        self.database_manager.add_music_catalog_track(
            entry["id"], entry["filename"], prompt, provider, model, Counter(self._tokens(prompt))
        )
        logger.debug("[MusicCatalog] Indexed track id=%s provider=%s model=%s.", entry["id"], provider, model)
        return entry

    def _rerank(
        self,
        prompt: str,
        candidates: Sequence[MusicCatalogCandidate],
    ) -> tuple[str, float] | None:
        if self._decision_provider is None:
            logger.debug("[MusicCatalog] Reranking skipped: no decision provider is configured.")
            return None

        choices = tuple(str(entry["id"]) for entry in candidates) + ("none",)
        questions = (
            ChoiceQuestion(
                name="best_candidate",
                instructions="Select the single catalog candidate ID that best serves the requested background music, or 'none' if none fit.",
                choices=choices,
            ),
            ScoreQuestion(
                name="musical_fit",
                instructions="Rate how closely the best candidate matches the requested mood, pacing, and instrumentation.",
                levels=("unrelated", "weak", "acceptable", "strong", "exact_match"),
                level_descriptions={
                    "unrelated": "Clashes in genre, mood, and tempo.",
                    "weak": "Shares only superficial tags.",
                    "acceptable": "Usable fallback mood but different instrumentation.",
                    "strong": "Matches mood, tempo, and primary instrumentation.",
                    "exact_match": "Indistinguishable fit for the requested cue.",
                },
            ),
            PredicateQuestion(
                name="reuse_recommended",
                instructions="Does the best candidate fit well enough to play immediately instead of paying to generate a new track?",
            ),
        )
        candidate_lines = "\n".join(f"- {c['id']}: {c.get('prompt', '')}" for c in candidates)
        input_text = f"Requested Music Prompt: {prompt}\n\nCatalog Candidates:\n{candidate_lines}"
        request = DecisionRequest(input_text=input_text, questions=questions)
        result = self._decision_provider.decide(request)
        cand = result.get_choice("best_candidate")
        fit = result.get_score("musical_fit")
        reuse = result.get_predicate("reuse_recommended")
        if cand.choice == "none":
            return None
        if not reuse.passed(0.80):
            return None
        normalized_score = round(fit.score / 4.0, 4)
        if fit.score < 3.0 and normalized_score >= self.match_threshold:
            return None
        return cand.choice, normalized_score

    @staticmethod
    def _tokens(text: str) -> list[str]:
        return _TOKEN_RE.findall(text.lower())
