"""Shared, unbudgeted theater lore reader and search index."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import logging
import math
import re
from threading import Lock
from typing import List, Literal
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, field_validator
import yaml

from components.theater_manager import Theater

logger = logging.getLogger(__name__)

MAX_LORE_DOCUMENT_CONTEXT_CHARS = 12_000
MAX_LORE_DOCUMENTS_LISTED = 100
StoryRole = Literal["responder", "planner", "recorder", "game"]
ROLE_DOCUMENTS: dict[StoryRole, str] = {
    "responder": "RESPONDER.md",
    "planner": "PLANNER.md",
    "recorder": "RECORDER.md",
    "game": "GAME.md",
}
ROLE_FILENAMES = {name.casefold() for name in ROLE_DOCUMENTS.values()}

# Turn queries are prose, unlike the short keyword queries sent to search_lore.
PROSE_STOP_WORDS = frozenset(
    "a an and are as at be been but by can could did do does for from had has have "
    "he her him his how i if in into is it its me my of on or our she so than that "
    "the their them then there these they this those to up us was we were what "
    "when where which who will with would you your".split()
)


_FRONTMATTER_OPEN_RE = re.compile(r"\A---[ \t]*\r?\n")
_FRONTMATTER_CLOSE_RE = re.compile(r"^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE)


class LoreFrontmatter(BaseModel):
    """Open Knowledge Format (OKF) YAML frontmatter for theater lore documents."""

    model_config = ConfigDict(extra="allow", frozen=True)

    type: str
    title: str | None = None
    description: str | None = None
    resource: str | None = None
    tags: tuple[str, ...] = ()
    status: str | None = None

    @field_validator("type")
    @classmethod
    def _validate_type(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("OKF frontmatter 'type' must be a non-empty string.")
        return stripped

    @field_validator("title", "description", "resource", "status")
    @classmethod
    def _strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("tags")
    @classmethod
    def _normalize_tags(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(tag.strip() for tag in value if tag.strip())

    def search_text(self) -> str:
        """Return text representation of frontmatter fields for TF-IDF indexing."""
        parts: list[str] = [self.type]
        if self.title:
            parts.append(self.title)
        if self.description:
            parts.append(self.description)
        if self.resource:
            parts.append(self.resource)
        if self.tags:
            parts.extend(self.tags)
        if self.status:
            parts.append(self.status)
        return " ".join(parts)

    def format_for_selector(self) -> str:
        """Format a compact single-line summary for decision-model prompts."""
        header = f"[{self.type}]"
        if self.title:
            header = f"{header} {self.title}"
        parts = [header]
        if self.description:
            parts.append(self.description)
        summary = " — ".join(parts)
        if self.tags:
            summary = f"{summary} (tags: {', '.join(self.tags)})"
        return summary


def parse_okf_frontmatter(content: str) -> tuple[LoreFrontmatter | None, str]:
    """Parse an optional leading OKF YAML frontmatter block and return (frontmatter, body)."""
    open_match = _FRONTMATTER_OPEN_RE.match(content)
    if open_match is None:
        return None, content
    close_match = _FRONTMATTER_CLOSE_RE.search(content, open_match.end())
    if close_match is None:
        return None, content
    raw_yaml = content[open_match.end():close_match.start()]
    parsed = yaml.safe_load(raw_yaml)
    if parsed is None:
        raise ValueError("OKF frontmatter block cannot be empty; 'type' is required.")
    frontmatter = LoreFrontmatter.model_validate(parsed)
    body = content[close_match.end():]
    return frontmatter, body


@dataclass(frozen=True)
class _IndexedLoreDocument:
    content: str
    body: str
    frontmatter: LoreFrontmatter | None
    counts: Counter[str]
    length: int


@dataclass(frozen=True)
class _LoreCorpus:
    documents: dict[str, _IndexedLoreDocument]
    document_frequencies: Counter[str]

    def inverse_document_frequency(self, term: str) -> float:
        return math.log((len(self.documents) + 1) / (self.document_frequencies[term] + 1)) + 1.0


@dataclass(frozen=True)
class LoreMatch:
    document: str
    score: float
    hit_rate: float
    snippet: str
    frontmatter: LoreFrontmatter | None = None


class LoreLibrary:
    """Encapsulate lore reading, indexing, caching, and searching."""

    def __init__(self, theater: Theater) -> None:
        if theater is None:
            raise ValueError("theater is required.")
        self.theater: Theater = theater

        self._lore_index_cache: _LoreCorpus | None = None
        self._lore_cache_lock: Lock = Lock()
        self._search_query_cache: dict[str, str] = {}

    def _visible_documents(self, role: StoryRole | None = None) -> list[str]:
        """Keep role instructions out of other consumers' lists and search indexes."""
        own_document = ROLE_DOCUMENTS[role] if role is not None else None
        return [
            path for path in self.theater.lore_documents()
            if PurePosixPath(path).name.casefold() not in ROLE_FILENAMES
            or path == own_document
        ]

    @property
    def theater_id(self) -> str:
        return self.theater.theater_id

    @staticmethod
    def extract_snippet(content: str, terms: List[str], max_len: int = 150) -> str:
        """Extract a short representative snippet around the first occurrence of any query term."""
        content_lower = content.lower()
        earliest_idx = -1
        for t in terms:
            idx = content_lower.find(t)
            if idx != -1:
                if earliest_idx == -1 or idx < earliest_idx:
                    earliest_idx = idx

        if earliest_idx == -1:
            snippet = content[:max_len].replace("\n", " ").strip()
            return f'"{snippet}..."' if len(content) > max_len else f'"{snippet}"'

        start = max(0, earliest_idx - 30)
        end = min(len(content), earliest_idx + max_len - 30)
        snippet = content[start:end].replace("\n", " ").strip()
        prefix = "..." if start > 0 else ""
        suffix = "..." if end < len(content) else ""
        return f'"{prefix}{snippet}{suffix}"'

    def _get_lore_corpus(self) -> _LoreCorpus:
        """Return cached pre-tokenized lore corpus index for the active theater."""
        with self._lore_cache_lock:
            if self._lore_index_cache is not None:
                return self._lore_index_cache

            documents: dict[str, _IndexedLoreDocument] = {}
            document_frequencies: Counter[str] = Counter()
            for doc_path in self._visible_documents():
                try:
                    content = self.theater.read_lore_document(doc_path)
                except Exception:
                    continue
                frontmatter, body = parse_okf_frontmatter(content)
                index_text = f"{frontmatter.search_text()}\n{body}" if frontmatter is not None else body
                tokens = re.findall(r"\w+", index_text.lower())
                counts = Counter(tokens)
                documents[doc_path] = _IndexedLoreDocument(
                    content=content,
                    body=body,
                    frontmatter=frontmatter,
                    counts=counts,
                    length=len(tokens),
                )
                document_frequencies.update(counts.keys())
            self._lore_index_cache = _LoreCorpus(documents, document_frequencies)
            return self._lore_index_cache

    @staticmethod
    def _rank_documents(
        corpus: _LoreCorpus, query_terms: list[str], idf: dict[str, float],
    ) -> list[tuple[str, float]]:
        scores: list[tuple[str, float]] = []
        for path, document in corpus.documents.items():
            if document.length == 0:
                continue
            score = sum(document.counts[term] / document.length * idf[term] for term in query_terms)
            if score > 0:
                scores.append((path, score))
        return sorted(scores, key=lambda item: item[1], reverse=True)

    def match_lore(self, text: str, *, limit: int) -> list[LoreMatch]:
        """Rank shared lore for prose and report IDF-weighted query term coverage."""
        terms = list(dict.fromkeys(
            term for term in re.findall(r"\w+", text.lower()) if term not in PROSE_STOP_WORDS
        ))
        if not terms or not self.theater_id:
            return []

        corpus = self._get_lore_corpus()
        idf = {term: corpus.inverse_document_frequency(term) for term in terms}
        total_query_weight = sum(idf.values())
        ranked = self._rank_documents(corpus, terms, idf)
        matches: list[LoreMatch] = []
        for path, score in ranked[:limit]:
            document = corpus.documents[path]
            matched_terms = [term for term in terms if document.counts[term]]
            hit_rate = sum(idf[term] for term in matched_terms) / total_query_weight
            strongest_term = max(matched_terms, key=idf.__getitem__)
            matches.append(LoreMatch(
                path,
                score,
                hit_rate,
                self.extract_snippet(document.body, [strongest_term]),
                frontmatter=document.frontmatter,
            ))
        return matches

    def get_frontmatter(self, document: str) -> LoreFrontmatter | None:
        """Return parsed OKF frontmatter for a visible lore document, if present."""
        if not self.theater_id:
            return None
        corpus = self._get_lore_corpus()
        indexed = corpus.documents.get(document)
        return indexed.frontmatter if indexed is not None else None

    def format_candidate_summary(self, document: str) -> str:
        """Return a decision-model summary line combining the path and OKF frontmatter."""
        frontmatter = self.get_frontmatter(document)
        if frontmatter is None:
            return f"- {document}"
        return f"- {document}: {frontmatter.format_for_selector()}"

    def clear_lore_cache(self) -> None:
        """Clear cached lore search index and cached query results."""
        with self._lore_cache_lock:
            self._lore_index_cache = None
            self._search_query_cache.clear()

    def read_lore(self, document: str = "", *, role: StoryRole | None = None) -> str:
        """List or read the theater's text-only lore documents.

        Call without ``document`` to list available text paths. Call again
        with one listed relative path to read it before planning characters or
        scenes.
        """
        if not self.theater_id:
            logger.warning("[LoreLibrary] Read lore called without active theater.")
            return "No theater is active, so no lore documents are available."

        if not document:
            documents = self._visible_documents(role)
            listed_documents = documents[:MAX_LORE_DOCUMENTS_LISTED]
            omission = (
                f"\n[+{len(documents) - len(listed_documents)} additional documents omitted.]"
                if len(documents) > len(listed_documents)
                else ""
            )
            logger.debug(
                "[LoreLibrary] Listing lore documents for theater=%s (total=%d, listed=%d)",
                self.theater_id,
                len(documents),
                len(listed_documents),
            )
            return (
                ("Available lore documents:\n" + "\n".join(f"- {path}" for path in listed_documents) + omission
                if documents
                else "No lore documents are available for this theater.")
            )

        clean_doc = str(document or "").strip().replace("\\", "/")
        normalized_doc = PurePosixPath(clean_doc).as_posix()
        if PurePosixPath(clean_doc).name.casefold() in ROLE_FILENAMES:
            if role is None or normalized_doc.casefold() != ROLE_DOCUMENTS[role].casefold():
                return "Error: Role instructions are private to their respective story module."
        if not clean_doc.lower().endswith((".txt", ".md")):
            prefix = clean_doc.rstrip("/") + "/"
            matching = [
                doc for doc in self._visible_documents(role)
                if doc.startswith(prefix)
            ]
            if matching:
                listed_matching = matching[:MAX_LORE_DOCUMENTS_LISTED]
                omission = (
                    f"\n[+{len(matching) - len(listed_matching)} additional documents omitted.]"
                    if len(matching) > len(listed_matching)
                    else ""
                )
                logger.debug(
                    "[LoreLibrary] Reading lore directory '%s' for theater=%s (matching=%d)",
                    clean_doc,
                    self.theater_id,
                    len(matching),
                )
                return (
                    f"Lore documents in '{clean_doc}':\n"
                    + "\n".join(f"- {path}" for path in listed_matching)
                    + omission
                )
        try:
            content = self.theater.read_lore_document(clean_doc)
        except ValueError as error:
            logger.warning(
                "[LoreLibrary] Failed to read lore document '%s' for theater=%s: %s",
                clean_doc,
                self.theater_id,
                error,
            )
            return f"Error: {error}"
        logger.debug(
            "[LoreLibrary] Read lore document '%s' for theater=%s (chars=%d)",
            clean_doc,
            self.theater_id,
            len(content),
        )
        _, body = parse_okf_frontmatter(content)
        excerpt = body[:MAX_LORE_DOCUMENT_CONTEXT_CHARS]
        suffix = "\n[Excerpt truncated for planner context.]" if len(body) > len(excerpt) else ""
        return f"Lore document: {clean_doc}\n\n{excerpt}{suffix}"

    def search_lore(self, query: str) -> str:
        """Perform a keyword search (TF-IDF based) across all text lore documents in the theater."""
        if not self.theater_id:
            logger.warning("[LoreLibrary] Search lore called without active theater.")
            return "No theater is active, so no lore documents are available."

        clean_query = str(query or "").strip()
        if not clean_query:
            return "Error: Search query cannot be empty."

        query_terms = re.findall(r"\w+", clean_query.lower())
        if not query_terms:
            return "Error: Search query must contain alphanumeric keywords."

        query_key = " ".join(query_terms)
        with self._lore_cache_lock:
            cached_result = self._search_query_cache.get(query_key)
        if cached_result is not None:
            logger.debug(
                "[LoreLibrary] Using cached search_lore result for query='%s' in theater=%s",
                clean_query,
                self.theater_id,
            )
            return cached_result

        corpus = self._get_lore_corpus()
        if not corpus.documents:
            return "No lore documents are available for this theater."

        unique_query_terms = list(dict.fromkeys(query_terms))
        idf = {term: corpus.inverse_document_frequency(term) for term in unique_query_terms}
        scores = self._rank_documents(corpus, query_terms, idf)

        if not scores:
            res_str = f"No matching lore documents found for query: '{clean_query}'"
        else:
            results_lines = [f"Lore search results for query '{clean_query}':"]
            for doc_path, score in scores[:10]:
                indexed_doc = corpus.documents[doc_path]
                snippet = self.extract_snippet(indexed_doc.body, unique_query_terms)
                if indexed_doc.frontmatter is not None:
                    results_lines.append(
                        f"- {doc_path} (score: {score:.4f}) — {indexed_doc.frontmatter.format_for_selector()}"
                    )
                else:
                    results_lines.append(f"- {doc_path} (score: {score:.4f})")
                if snippet:
                    results_lines.append(f"  Snippet: {snippet}")
            res_str = "\n".join(results_lines)

        with self._lore_cache_lock:
            self._search_query_cache[query_key] = res_str

        logger.debug(
            "[LoreLibrary] Searched lore for query='%s' in theater=%s (matches=%d)",
            clean_query,
            self.theater_id,
            len(scores),
        )

        return res_str

    def get_lore_context(self, *, role: StoryRole | None = None) -> str:
        """Pin the complete role guide, followed by the shared lore catalog."""
        if not self.theater_id:
            return ""
        documents = self._visible_documents(role)
        if not documents:
            return ""
        top_level_files: list[str] = []
        top_level_dirs: set[str] = set()
        expanded_files: list[str] = []
        for doc in documents:
            parts = doc.split("/")
            if role is not None and doc == ROLE_DOCUMENTS[role]:
                content = self.theater.read_lore_document(doc)
                _, body = parse_okf_frontmatter(content)
                expanded_files.append(f"# Pinned {role.title()} Instructions ({doc})\n{body}")
            else:
                if len(parts) == 1:
                    top_level_files.append(doc)
                else:
                    top_level_dirs.add(parts[0] + "/")
        items = (
            [f"- {d} (directory)" for d in sorted(top_level_dirs)]
            + [f"- {f}" for f in sorted(top_level_files)]
        )
        return "\n".join(expanded_files + items[:MAX_LORE_DOCUMENTS_LISTED])
