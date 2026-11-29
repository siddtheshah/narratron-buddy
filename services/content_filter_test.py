"""Tests for the server-side objectionable content filter."""

from __future__ import annotations

import pytest

from services.content_filter import ContentFilter, DEFAULT_REJECTION_MESSAGE, default_content_filter


@pytest.mark.parametrize(
    "text",
    [
        "",
        "   ",
        "The knight swings a bastard sword at the goblin assassin!",
        "A hellhound emerges from the obsidian cavern.",
        "Kill the dragon before it reaches the bridge!",
        "Let's explore the Scunthorpe ruins and inspect the classic lantern.",
        "I roll 1d20+5 for stealth.",
    ],
)
def test_content_filter_allows_normal_tabletop_text(text: str) -> None:
    decision = default_content_filter.check_text(text)
    assert decision.allowed is True
    assert decision.reason is None


@pytest.mark.parametrize(
    "text",
    [
        "Go kill yourself right now",
        "k\u200by\u200bs",
        "You are a r3tard",
        "Stop acting like a fagg000t",
        "heil hitler",
        "absolute f4ggot",
    ],
)
def test_content_filter_blocks_objectionable_text_and_obfuscation(text: str) -> None:
    decision = default_content_filter.check_text(text)
    assert decision.allowed is False
    assert decision.reason == DEFAULT_REJECTION_MESSAGE


def test_content_filter_supports_explicit_configuration() -> None:
    custom = ContentFilter(
        blocked_terms=frozenset({"forbiddenword"}),
        blocked_phrases=("bad phrase",),
        rejection_message="Custom rejection.",
    )
    assert custom.check_text("A completely benign message").allowed is True
    term_result = custom.check_text("Contains FORBIDDENWORD inside")
    assert term_result.allowed is False
    assert term_result.reason == "Custom rejection."
    phrase_result = custom.check_text("This has a b4d   phr4se!")
    assert phrase_result.allowed is False
    assert phrase_result.reason == "Custom rejection."
