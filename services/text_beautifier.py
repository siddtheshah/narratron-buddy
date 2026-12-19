"""TextBeautifier service for applying visual and emotive text effects to adventure mode scenes.

Uses a DecisionProvider to identify spans of high emotion, intensity, magic, or suspense,
and apply kinetic effects (vibrate, glitch, flame, pulse, glow, wave, drip) and expressive
fonts (cinematic, lacquer, bangers, medieval, glitch).
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import re
import time

from pydantic import JsonValue

from providers.decision_provider import (
    ChoiceQuestion,
    DecisionProvider,
    DecisionRequest,
    MAX_CHOICE_OPTIONS,
)

logger = logging.getLogger(__name__)

EFFECTS: dict[str, str] = {
    "vibrate": "Trembling with terror, seismic rumbles, shouting, explosive impacts.",
    "glitch": "Reality tearing, cybernetic corruption, eerie distortion.",
    "flame": "Fiery wrath, burning infernos, scorching heat.",
    "pulse": "Throbbing dread, heartbeat suspense, slow surging power.",
    "glow": "Soft ethereal halos, divine blessings, luminescent runes.",
    "wave": "Hypnotic water ripples, ghostly whispers, eerie melodic singing.",
    "drip": "Viscous horror, messages written in blood, ominous oozing dread.",
    "none": "Neutral or normal delivery.",
}

FONTS: dict[str, str] = {
    "cinematic": "Grand, regal, epic announcements.",
    "lacquer": "Horrifying, psychological dread, raw dripping scratch.",
    "bangers": "Loud comic punch, sudden shouting.",
    "medieval": "Ancient arcane scrolls, runes, fantasy.",
    "glitch": "Futuristic, corrupted digital text.",
    "default": "Standard typography.",
}

ALLOWED_EFFECTS: set[str] = set(EFFECTS.keys())
ALLOWED_FONTS: set[str] = set(FONTS.keys())

_EFFECT_CHOICES: tuple[str, ...] = (
    "none",
    "vibrate",
    "glitch",
    "flame",
    "pulse",
    "glow",
    "wave",
    "drip",
)
_FONT_CHOICES: tuple[str, ...] = (
    "default",
    "cinematic",
    "lacquer",
    "bangers",
    "medieval",
    "glitch",
)


@dataclass(frozen=True)
class _CandidateSpan:
    name: str
    text: str
    start: int
    end: int


def _generate_candidate_spans(text: str) -> list[_CandidateSpan]:
    candidates: list[_CandidateSpan] = []

    # 1. Look for uppercase phrases of 2+ words/letters, or quoted text
    #    (ignoring apostrophes inside contractions and possessives).
    pattern = re.compile(
        r'\b[A-Z]{2,}(?:\s+[A-Z]{2,})*[!?]*|"[^"\n]+"|(?<!\w)\'(?:[^\'\n]|(?<=\w)\'(?=\w))+\'(?!\w)'
    )
    matches: list[tuple[int, int]] = []
    for m in pattern.finditer(text):
        matches.append((m.start(), m.end()))

    if matches:
        cursor = 0
        for m_start, m_end in matches:
            if m_start > cursor:
                prefix_text = text[cursor:m_start]
                if prefix_text.strip():
                    candidates.append(
                        _CandidateSpan(
                            name=f"span_{len(candidates) + 1}",
                            text=prefix_text.strip(),
                            start=cursor,
                            end=m_start,
                        )
                    )
            match_text = text[m_start:m_end]
            if match_text.strip():
                candidates.append(
                    _CandidateSpan(
                        name=f"span_{len(candidates) + 1}",
                        text=match_text.strip(),
                        start=m_start,
                        end=m_end,
                    )
                )
            cursor = m_end
        if cursor < len(text):
            suffix_text = text[cursor:]
            if suffix_text.strip():
                candidates.append(
                    _CandidateSpan(
                        name=f"span_{len(candidates) + 1}",
                        text=suffix_text.strip(),
                        start=cursor,
                        end=len(text),
                    )
                )
    else:
        # 2. Try splitting by sentence or clause punctuation (. ? ! , ; : —)
        clause_pattern = re.compile(r"[^,;:.!?—\n]+[,;:.!?—\n]*")
        clause_matches = [
            (m.start(), m.end())
            for m in clause_pattern.finditer(text)
            if text[m.start() : m.end()].strip()
        ]
        if len(clause_matches) > 1:
            for m_start, m_end in clause_matches:
                while m_start < m_end and text[m_start].isspace():
                    m_start += 1
                while m_end > m_start and text[m_end - 1].isspace():
                    m_end -= 1
                cand_text = text[m_start:m_end]
                if cand_text:
                    candidates.append(
                        _CandidateSpan(
                            name=f"span_{len(candidates) + 1}",
                            text=cand_text,
                            start=m_start,
                            end=m_end,
                        )
                    )

    if not candidates:
        candidates.append(
            _CandidateSpan(
                name="span_1",
                text=text.strip(),
                start=0,
                end=len(text),
            )
        )

    if len(candidates) + 1 > MAX_CHOICE_OPTIONS:
        raise ValueError(
            f"Text generates {len(candidates)} candidate spans ({len(candidates) + 1} options including 'none'), "
            f"exceeding the maximum of {MAX_CHOICE_OPTIONS} options supported by DecisionProvider. "
            "Shorten the input text."
        )

    return candidates


class TextBeautifier:
    """Applies kinetic and typographical text effects to spans of story planner text."""

    def __init__(self, decision_provider: DecisionProvider) -> None:
        """Create a beautifier backed by the supplied DecisionProvider."""
        self._decision_provider = decision_provider
        self.model = decision_provider.model

    @property
    def decision_provider(self) -> DecisionProvider:
        return self._decision_provider

    def beautify_text(self, text: str) -> list[dict[str, JsonValue]]:
        """Annotate a single text string into spans with text effects and fonts."""
        if type(text) is not str:
            raise TypeError(f"text must be a str, got {type(text).__name__}")

        if not text.strip():
            return []

        start_t = time.monotonic()
        logger.info(
            "[TextBeautifier] beautify_text starting (model=%s, %d chars): '%.60s'",
            self.model,
            len(text),
            text,
        )

        candidates = _generate_candidate_spans(text)
        candidate_map = {c.name: c for c in candidates}
        span_names = tuple(c.name for c in candidates)

        candidate_lines = [f'- {c.name}: "{c.text}"' for c in candidates]
        evidence = "Candidate Narration Spans:\n" + "\n".join(candidate_lines)

        request = DecisionRequest(
            input_text=evidence,
            questions=(
                ChoiceQuestion(
                    name="highlight_span",
                    instructions="Which candidate span carries the peak kinetic/emotional impact and should receive visual text styling?",
                    choices=(*span_names, "none"),
                ),
                ChoiceQuestion(
                    name="kinetic_effect",
                    instructions="Select the kinetic text animation effect for the highlighted span.",
                    choices=_EFFECT_CHOICES,
                ),
                ChoiceQuestion(
                    name="display_font",
                    instructions="Select the display font family for the highlighted span.",
                    choices=_FONT_CHOICES,
                ),
            ),
        )

        result = self._decision_provider.decide(request)
        highlight_span = result.get_choice("highlight_span")
        kinetic_effect = result.get_choice("kinetic_effect")
        display_font = result.get_choice("display_font")

        if highlight_span.choice != "none" and highlight_span.choice in candidate_map:
            chosen = candidate_map[highlight_span.choice]
            prefix = text[: chosen.start]
            span_text = text[chosen.start : chosen.end]
            suffix = text[chosen.end :]

            effect = (
                kinetic_effect.choice
                if kinetic_effect.choice in ALLOWED_EFFECTS
                else "none"
            )
            font = (
                display_font.choice
                if display_font.choice in ALLOWED_FONTS
                else "default"
            )

            spans: list[dict[str, JsonValue]] = []
            if prefix:
                spans.append({"text": prefix, "effect": "none", "font": "default", "color": None})
            spans.append(
                {
                    "text": span_text,
                    "effect": effect,
                    "font": font,
                    "color": None,
                }
            )
            if suffix:
                spans.append({"text": suffix, "effect": "none", "font": "default", "color": None})
        else:
            spans = [{"text": text, "effect": "none", "font": "default", "color": None}]

        elapsed = time.monotonic() - start_t
        applied = [
            f"'{s['text']}' -> {s['effect']}/{s['font']}"
            for s in spans
            if s.get("effect") != "none" or s.get("font") != "default"
        ]
        logger.info(
            "[TextBeautifier] beautify_text succeeded in %.2fs returning %d span(s)%s",
            elapsed,
            len(spans),
            f" (applied: {', '.join(applied)})" if applied else " (all default/none)",
        )
        return spans

    def beautify_scene(
        self,
        narration: str | None,
        dialogue: list[dict[str, JsonValue]],
    ) -> dict[str, JsonValue]:
        """Annotate narration and dialogue lines for an adventure scene.

        Returns:
            {
                "narration": str,
                "narration_spans": list[dict[str, JsonValue]],
                "dialogue": list[dict[str, JsonValue]],  # with 'spans' added to each item
            }
        """
        if narration is None:
            narration = ""
        elif type(narration) is not str:
            raise TypeError(f"narration must be a str or None, got {type(narration).__name__}")

        if type(dialogue) is not list:
            raise TypeError(f"dialogue must be a list, got {type(dialogue).__name__}")

        for idx, item in enumerate(dialogue):
            if type(item) is not dict:
                raise TypeError(f"dialogue[{idx}] must be a dict, got {type(item).__name__}")

        clean_narration = narration.strip()
        cleaned_dialogue: list[dict[str, JsonValue]] = [dict(item) for item in dialogue]

        if not clean_narration and not cleaned_dialogue:
            return {
                "narration": narration,
                "narration_spans": [],
                "dialogue": cleaned_dialogue,
            }

        start_t = time.monotonic()
        logger.info(
            "[TextBeautifier] beautify_scene starting (model=%s): narration_len=%d, dialogue_count=%d",
            self.model,
            len(clean_narration),
            len(cleaned_dialogue),
        )

        narration_spans = self.beautify_text(narration) if clean_narration else []
        result_dialogue: list[dict[str, JsonValue]] = []
        for item in cleaned_dialogue:
            line_item = dict(item)
            raw_text = line_item.get("text")
            line_text = str(raw_text) if raw_text is not None else ""
            line_item["spans"] = self.beautify_text(line_text) if line_text.strip() else []
            result_dialogue.append(line_item)

        elapsed = time.monotonic() - start_t
        logger.info(
            "[TextBeautifier] beautify_scene succeeded in %.2fs: narration_spans=%d, dialogue_lines=%d",
            elapsed,
            len(narration_spans),
            len(result_dialogue),
        )
        return {
            "narration": narration,
            "narration_spans": narration_spans,
            "dialogue": result_dialogue,
        }
