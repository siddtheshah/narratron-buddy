"""Server-side objectionable content filter for shared user-generated text.

Screens shared text surfaces (theater chat, story suggestions, canvas text
annotations, and public profile bios) for severe hate speech, slurs,
self-harm incitement, and explicit abusive harassment while avoiding false
positives on normal tabletop storytelling vocabulary.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


DEFAULT_REJECTION_MESSAGE: str = (
    "Your message was blocked by the content filter. Please keep shared content respectful."
)

_ZERO_WIDTH_RE: re.Pattern[str] = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_NON_ALNUM_SEP_RE: re.Pattern[str] = re.compile(r"[^a-z0-9\s]+")
_WHITESPACE_RE: re.Pattern[str] = re.compile(r"\s+")
_REPEATED_CHAR_RE: re.Pattern[str] = re.compile(r"(.)\1{2,}")

_LEET_TRANSLATION: dict[int, str] = str.maketrans(
    {
        "0": "o",
        "1": "i",
        "3": "e",
        "4": "a",
        "5": "s",
        "7": "t",
        "@": "a",
        "$": "s",
    }
)

# Whole-word severe slurs, hate terms, and explicit abusive/self-harm terms.
# Kept intentionally focused on unambiguous objectionable content so normal
# tabletop RPG narration (e.g. "goblin", "assassin", "hellhound", "bastard sword")
# is never false-positived.
_BLOCKED_EXACT_TERMS: frozenset[str] = frozenset(
    {
        "nigger",
        "niggers",
        "nigga",
        "niggas",
        "faggot",
        "faggots",
        "kike",
        "kikes",
        "spic",
        "spics",
        "chink",
        "chinks",
        "wetback",
        "wetbacks",
        "tranny",
        "trannies",
        "retard",
        "retards",
        "retarded",
        "cunt",
        "cunts",
        "kys",
        "pedo",
        "pedophile",
        "pedophiles",
    }
)

# Multi-word explicit harassment / self-harm incitement / CSAM / hate phrases.
_BLOCKED_PHRASES: tuple[str, ...] = (
    "kill yourself",
    "kill urself",
    "go kill yourself",
    "commit suicide",
    "hang yourself",
    "neck yourself",
    "child porn",
    "child pornography",
    "white power",
    "heil hitler",
    "gas the jews",
    "rape you",
    "going to rape",
)


@dataclass(frozen=True)
class ModerationDecision:
    """Result of screening a piece of user-generated text."""

    allowed: bool
    reason: str | None = None


def _normalize_for_filter(text: str) -> str:
    """Normalize Unicode, strip zero-width chars, fold leetspeak, and collapse spacing."""
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_folded = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    without_zw = _ZERO_WIDTH_RE.sub("", ascii_folded).lower()
    translated = without_zw.translate(_LEET_TRANSLATION)
    cleaned = _NON_ALNUM_SEP_RE.sub(" ", translated)
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


class ContentFilter:
    """Deterministic text filter for shared user-generated content."""

    def __init__(
        self,
        blocked_terms: frozenset[str] = _BLOCKED_EXACT_TERMS,
        blocked_phrases: tuple[str, ...] = _BLOCKED_PHRASES,
        rejection_message: str = DEFAULT_REJECTION_MESSAGE,
    ) -> None:
        self._blocked_terms = frozenset(term.strip().lower() for term in blocked_terms if term.strip())
        self._blocked_phrases = tuple(phrase.strip().lower() for phrase in blocked_phrases if phrase.strip())
        self._rejection_message = rejection_message

    def check_text(self, text: str) -> ModerationDecision:
        """Return whether *text* passes objectionable content screening."""
        if not text or not text.strip():
            return ModerationDecision(allowed=True)

        normalized = _normalize_for_filter(text)
        if not normalized:
            return ModerationDecision(allowed=True)

        collapsed = _REPEATED_CHAR_RE.sub(r"\1", normalized)
        candidate_strings = (normalized, collapsed)

        for candidate in candidate_strings:
            tokens = candidate.split()
            for token in tokens:
                if token in self._blocked_terms:
                    return ModerationDecision(allowed=False, reason=self._rejection_message)
            padded = f" {candidate} "
            for phrase in self._blocked_phrases:
                if f" {phrase} " in padded:
                    return ModerationDecision(allowed=False, reason=self._rejection_message)

        return ModerationDecision(allowed=True)


default_content_filter: ContentFilter = ContentFilter()
