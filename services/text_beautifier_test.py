import unittest
from unittest.mock import MagicMock

from providers.decision_provider import (
    ChoiceAnswer,
    DecisionProvider,
    DecisionProviderError,
    DecisionRequest,
    DecisionResult,
)
from services.text_beautifier import (
    ALLOWED_EFFECTS,
    ALLOWED_FONTS,
    TextBeautifier,
)


class TestTextBeautifier(unittest.TestCase):
    def setUp(self) -> None:
        self.mock_decision_provider = MagicMock(spec=DecisionProvider)
        self.mock_decision_provider.model = "gemini-decision-2"
        self.mock_decision_provider.id = "mock-dp"
        self.mock_decision_provider.display_name = "Mock Decision Provider"

    def test_initialization_uses_supplied_decision_provider(self) -> None:
        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        self.assertIs(beautifier.decision_provider, self.mock_decision_provider)
        self.assertEqual(beautifier.model, "gemini-decision-2")

    def test_argument_validation(self) -> None:
        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        with self.assertRaises(TypeError):
            beautifier.beautify_text(123)  # type: ignore[arg-type]

        with self.assertRaises(TypeError):
            beautifier.beautify_scene(123, [])  # type: ignore[arg-type]

        with self.assertRaises(TypeError):
            beautifier.beautify_scene("valid", "not-a-list")  # type: ignore[arg-type]

        with self.assertRaises(TypeError):
            beautifier.beautify_scene("valid", ["not-a-dict"])  # type: ignore[list-item]

    def test_empty_text_returns_empty_spans(self) -> None:
        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        self.assertEqual(beautifier.beautify_text(""), [])
        self.assertEqual(beautifier.beautify_text("   "), [])
        self.mock_decision_provider.decide.assert_not_called()

    def test_beautify_scene_empty_returns_clean(self) -> None:
        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        res = beautifier.beautify_scene("", [])
        self.assertEqual(res["narration"], "")
        self.assertEqual(res["narration_spans"], [])
        self.assertEqual(res["dialogue"], [])
        self.mock_decision_provider.decide.assert_not_called()

    def test_beautify_text_routes_to_decision_provider(self) -> None:
        self.mock_decision_provider.decide.return_value = DecisionResult(
            provider="mock-dp",
            model="gemini-decision-2",
            answers={
                "highlight_span": ChoiceAnswer(name="highlight_span", choice="span_2"),
                "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="vibrate"),
                "display_font": ChoiceAnswer(name="display_font", choice="bangers"),
            },
        )

        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        input_text = (
            "The cavern floor fractures with a DEAFENING CRACK as an ancient dragon erupts from the molten chasm!"
        )
        spans = beautifier.beautify_text(input_text)

        self.mock_decision_provider.decide.assert_called_once()

        req: DecisionRequest = self.mock_decision_provider.decide.call_args[0][0]
        self.assertIn("Candidate Narration Spans:", req.input_text)
        self.assertIn("DEAFENING CRACK", req.input_text)
        self.assertEqual(len(req.questions), 3)

        q_highlight = req.questions[0]
        self.assertEqual(q_highlight.name, "highlight_span")
        self.assertEqual(q_highlight.question_type, "choice")
        self.assertIn("span_2", q_highlight.choices)
        self.assertIn("none", q_highlight.choices)

        q_effect = req.questions[1]
        self.assertEqual(q_effect.name, "kinetic_effect")
        self.assertIn("vibrate", q_effect.choices)
        self.assertIn("none", q_effect.choices)

        q_font = req.questions[2]
        self.assertEqual(q_font.name, "display_font")
        self.assertIn("bangers", q_font.choices)
        self.assertIn("default", q_font.choices)

        self.assertEqual(len(spans), 3)
        self.assertEqual(
            spans[0],
            {"text": "The cavern floor fractures with a ", "effect": "none", "font": "default", "color": None},
        )
        self.assertEqual(
            spans[1],
            {"text": "DEAFENING CRACK", "effect": "vibrate", "font": "bangers", "color": None},
        )
        self.assertEqual(
            spans[2],
            {"text": " as an ancient dragon erupts from the molten chasm!", "effect": "none", "font": "default", "color": None},
        )
        self.assertEqual("".join(str(s["text"]) for s in spans), input_text)

    def test_decision_provider_none_highlight_produces_plain_span(self) -> None:
        self.mock_decision_provider.decide.return_value = DecisionResult(
            provider="mock-dp",
            model="gemini-decision-2",
            answers={
                "highlight_span": ChoiceAnswer(name="highlight_span", choice="none"),
                "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="none"),
                "display_font": ChoiceAnswer(name="display_font", choice="default"),
            },
        )

        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        input_text = "Morning light rests on the table."
        spans = beautifier.beautify_text(input_text)

        self.mock_decision_provider.decide.assert_called_once()
        self.assertEqual(
            spans,
            [{"text": input_text, "effect": "none", "font": "default", "color": None}],
        )

    def test_beautify_text_propagates_decision_provider_error(self) -> None:
        self.mock_decision_provider.decide.side_effect = DecisionProviderError("Provider unavailable")

        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        with self.assertRaises(DecisionProviderError):
            beautifier.beautify_text("Watch out!")

    def test_beautify_scene_with_decision_provider(self) -> None:
        self.mock_decision_provider.decide.side_effect = [
            DecisionResult(
                provider="mock-dp",
                model="gemini-decision-2",
                answers={
                    "highlight_span": ChoiceAnswer(name="highlight_span", choice="span_1"),
                    "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="pulse"),
                    "display_font": ChoiceAnswer(name="display_font", choice="cinematic"),
                },
            ),
            DecisionResult(
                provider="mock-dp",
                model="gemini-decision-2",
                answers={
                    "highlight_span": ChoiceAnswer(name="highlight_span", choice="none"),
                    "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="none"),
                    "display_font": ChoiceAnswer(name="display_font", choice="default"),
                },
            ),
        ]

        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        res = beautifier.beautify_scene(
            narration="The altar hums.",
            dialogue=[{"speaker": "Aria", "text": "Stay back.", "kind": "speech"}],
        )

        self.assertEqual(self.mock_decision_provider.decide.call_count, 2)
        self.assertEqual(res["narration"], "The altar hums.")
        narration_spans = res["narration_spans"]
        self.assertEqual(
            narration_spans,
            [{"text": "The altar hums.", "effect": "pulse", "font": "cinematic", "color": None}],
        )
        dialogue = res["dialogue"]
        self.assertEqual(
            dialogue,
            [
                {
                    "speaker": "Aria",
                    "text": "Stay back.",
                    "kind": "speech",
                    "spans": [{"text": "Stay back.", "effect": "none", "font": "default", "color": None}],
                }
            ],
        )

    def test_logging_in_beautify_text(self) -> None:
        self.mock_decision_provider.decide.return_value = DecisionResult(
            provider="mock-dp",
            model="gemini-decision-2",
            answers={
                "highlight_span": ChoiceAnswer(name="highlight_span", choice="span_2"),
                "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="flame"),
                "display_font": ChoiceAnswer(name="display_font", choice="bangers"),
            },
        )

        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        with self.assertLogs("services.text_beautifier", level="INFO") as log_context:
            beautifier.beautify_text("The ancient gate EXPLODES IN FIRE!")

        log_output = "\n".join(log_context.output)
        self.assertIn("beautify_text starting", log_output)
        self.assertIn("beautify_text succeeded", log_output)
        self.assertIn("EXPLODES IN FIRE!", log_output)
        self.assertIn("flame/bangers", log_output)

    def test_logging_in_beautify_scene(self) -> None:
        self.mock_decision_provider.decide.return_value = DecisionResult(
            provider="mock-dp",
            model="gemini-decision-2",
            answers={
                "highlight_span": ChoiceAnswer(name="highlight_span", choice="none"),
                "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="none"),
                "display_font": ChoiceAnswer(name="display_font", choice="default"),
            },
        )

        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        with self.assertLogs("services.text_beautifier", level="INFO") as log_context:
            beautifier.beautify_scene("Quiet night.", [])

        log_output = "\n".join(log_context.output)
        self.assertIn("beautify_scene starting", log_output)
        self.assertIn("beautify_scene succeeded", log_output)

    def test_allowed_effects_and_fonts_definitions(self) -> None:
        self.assertIn("drip", ALLOWED_EFFECTS)
        self.assertNotIn("scintillate", ALLOWED_EFFECTS)
        self.assertIn("lacquer", ALLOWED_FONTS)

    def test_apostrophes_do_not_split_words_into_quoted_spans(self) -> None:
        self.mock_decision_provider.decide.return_value = DecisionResult(
            provider="mock-dp",
            model="gemini-decision-2",
            answers={
                "highlight_span": ChoiceAnswer(name="highlight_span", choice="span_1"),
                "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="glow"),
                "display_font": ChoiceAnswer(name="display_font", choice="default"),
            },
        )

        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        input_text = (
            "The warming amber light of Toby's annex radio hums to life. "
            "Outside, the blizzard howls, but the young telegraph clerk's voice comes through clear."
        )
        spans = beautifier.beautify_text(input_text)

        req: DecisionRequest = self.mock_decision_provider.decide.call_args[0][0]
        self.assertNotIn('"\'s annex', req.input_text)
        self.assertIn('- span_1: "The warming amber light of Toby\'s annex radio hums to life."', req.input_text)
        self.assertIn('- span_4: "but the young telegraph clerk\'s voice comes through clear."', req.input_text)
        self.assertEqual("".join(str(s["text"]) for s in spans), input_text)

    def test_single_quoted_phrase_still_matches_with_internal_apostrophe(self) -> None:
        self.mock_decision_provider.decide.return_value = DecisionResult(
            provider="mock-dp",
            model="gemini-decision-2",
            answers={
                "highlight_span": ChoiceAnswer(name="highlight_span", choice="span_2"),
                "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="wave"),
                "display_font": ChoiceAnswer(name="display_font", choice="default"),
            },
        )

        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)
        input_text = "He whispered 'don't move' in the dark."
        spans = beautifier.beautify_text(input_text)

        self.assertEqual(len(spans), 3)
        self.assertEqual(spans[1]["text"], "'don't move'")
        self.assertEqual(spans[1]["effect"], "wave")
        self.assertEqual("".join(str(s["text"]) for s in spans), input_text)

    def test_decision_provider_rejects_spans_exceeding_decision_provider_limit(self) -> None:
        beautifier = TextBeautifier(decision_provider=self.mock_decision_provider)

        # Generate text with 300 distinct clause/punctuation segments so candidates exceed MAX_CHOICE_OPTIONS (255)
        excessive_text = ", ".join(f"clause {i}" for i in range(300))

        with self.assertRaises(ValueError) as ctx:
            beautifier.beautify_text(excessive_text)

        self.assertIn("exceeding the maximum", str(ctx.exception))
        self.mock_decision_provider.decide.assert_not_called()


if __name__ == "__main__":
    unittest.main()
