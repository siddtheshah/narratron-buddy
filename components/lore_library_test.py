"""Unit tests for the shared, unbudgeted ``LoreLibrary``."""

import unittest
from unittest.mock import MagicMock, patch

from components.theater_manager import Theater
from components.lore_library import LoreLibrary


class TestLoreLibrary(unittest.TestCase):
    def setUp(self) -> None:
        self.theater = MagicMock(spec=Theater)
        self.theater.theater_id = "library_theater"
        self.documents = [
            "RESPONDER.md",
            "PLANNER.md",
            "RECORDER.md",
            "GAME.md",
            "read_premise.txt",
            "history/first_age.txt",
            "history/second_age.txt",
            "bestiary.txt",
        ]
        self.contents = {
            "RESPONDER.md": "Resolve the eclipse scene immediately.",
            "PLANNER.md": "Secret faction priorities and hidden clocks.",
            "RECORDER.md": "Track inventory, location, and committed game state.",
            "GAME.md": "Play Ivory pieces and narrate dramatic captures.",
            "read_premise.txt": "An eclipse hangs over Eldoria.",
            "history/first_age.txt": "The starblade was forged by the first king.",
            "history/second_age.txt": "A century of peace followed.",
            "bestiary.txt": "Shadow beasts hunt beneath the eclipse.",
        }
        self.theater.lore_documents.return_value = self.documents
        self.theater.read_lore_document.side_effect = self._read_document
        self.library = LoreLibrary(self.theater)

    def _read_document(self, document: str) -> str:
        try:
            return self.contents[document]
        except KeyError as exc:
            raise ValueError(f"Unknown lore document: {document}") from exc

    def test_requires_theater(self) -> None:
        with self.assertRaisesRegex(ValueError, "theater is required"):
            LoreLibrary(None)  # type: ignore[arg-type]

    def test_lists_available_documents(self) -> None:
        result = self.library.read_lore()

        self.assertIn("Available lore documents:", result)
        for document in self.documents[4:]:
            self.assertIn(f"- {document}", result)
        self.assertNotIn("RESPONDER.md", result)
        self.assertNotIn("PLANNER.md", result)
        self.assertNotIn("RECORDER.md", result)
        self.assertNotIn("GAME.md", result)

    def test_limits_document_listing_without_limiting_calls(self) -> None:
        self.theater.lore_documents.return_value = [f"doc-{index}.txt" for index in range(5)]

        with patch("components.lore_library.MAX_LORE_DOCUMENTS_LISTED", 2):
            first = self.library.read_lore()
            second = self.library.read_lore()

        self.assertIn("doc-0.txt", first)
        self.assertIn("doc-1.txt", first)
        self.assertNotIn("doc-2.txt", first)
        self.assertIn("[+3 additional documents omitted.]", first)
        self.assertEqual(second, first)

    def test_lists_documents_in_a_directory(self) -> None:
        result = self.library.read_lore("history")

        self.assertIn("Lore documents in 'history':", result)
        self.assertIn("history/first_age.txt", result)
        self.assertIn("history/second_age.txt", result)
        self.assertNotIn("bestiary.txt", result)

    def test_normalizes_windows_path_before_reading(self) -> None:
        result = self.library.read_lore("history\\first_age.txt")

        self.assertIn("The starblade was forged", result)
        self.theater.read_lore_document.assert_called_with("history/first_age.txt")

    def test_strips_leading_lore_prefix_when_reading_document(self) -> None:
        result = self.library.read_lore("lore/bestiary.txt")

        self.assertIn("Shadow beasts", result)
        self.theater.read_lore_document.assert_called_with("bestiary.txt")

    def test_strips_dot_slash_lore_prefix_and_preserves_role_privacy(self) -> None:
        self.contents["PLANNER.md"] = "planner private"

        self.assertIn("private", self.library.read_lore("./lore/PLANNER.md", role="responder"))
        self.assertIn("planner private", self.library.read_lore("lore/PLANNER.md", role="planner"))

    def test_returns_read_errors_without_raising(self) -> None:
        result = self.library.read_lore("missing.txt")

        self.assertEqual(result, "Error: Unknown lore document: missing.txt")

    def test_truncates_long_document_content(self) -> None:
        self.contents["bestiary.txt"] = "abcdefghij"

        with patch("components.lore_library.MAX_LORE_DOCUMENT_CONTEXT_CHARS", 5):
            result = self.library.read_lore("bestiary.txt")

        self.assertIn("abcde", result)
        self.assertNotIn("fghij", result)
        self.assertIn("[Excerpt truncated for planner context.]", result)

    def test_search_returns_matching_results_and_snippets(self) -> None:
        result = self.library.search_lore("starblade king")

        self.assertTrue(result.startswith("Lore search results for query 'starblade king':"))
        self.assertIn("history/first_age.txt", result)
        self.assertIn("Snippet:", result)

    def test_search_validates_query(self) -> None:
        self.assertEqual(self.library.search_lore(""), "Error: Search query cannot be empty.")
        self.assertEqual(
            self.library.search_lore("---"),
            "Error: Search query must contain alphanumeric keywords.",
        )

    def test_prose_matches_measure_weighted_coverage_without_repeated_words(self) -> None:
        self.documents[:] = ["cover.md", "strong.md", "weak.md"]
        self.contents.update({
            "cover.md": "The council convenes.",
            "strong.md": "The council hid the starblade.",
            "weak.md": "The council called a meeting.",
        })
        matches = self.library.match_lore("The council and the starblade, the starblade!", limit=2)

        self.assertEqual([match.document for match in matches], ["strong.md", "cover.md"])
        self.assertEqual(matches[0].hit_rate, 1.0)
        self.assertLess(matches[1].hit_rate, 0.5)
        self.assertIn("hid the starblade", matches[0].snippet)
        self.assertEqual(self.library.match_lore("And the", limit=2), [])
        self.assertEqual(self.library.match_lore("Unknown", limit=2), [])
        self.assertEqual(self.theater.read_lore_document.call_count, 3)

    def test_search_caches_index_and_query_results(self) -> None:
        first = self.library.search_lore("starblade")
        reads_after_first_search = self.theater.read_lore_document.call_count
        self.contents["history/first_age.txt"] = "The weapon has vanished."

        second = self.library.search_lore("starblade")

        self.assertEqual(second, first)
        self.assertEqual(
            self.theater.read_lore_document.call_count,
            reads_after_first_search,
        )

    def test_clear_cache_rebuilds_search_results(self) -> None:
        self.library.search_lore("starblade")
        reads_after_first_search = self.theater.read_lore_document.call_count
        self.contents["history/first_age.txt"] = "The weapon has vanished."

        self.library.clear_lore_cache()
        result = self.library.search_lore("starblade")

        self.assertEqual(
            result,
            "No matching lore documents found for query: 'starblade'",
        )
        self.assertGreater(
            self.theater.read_lore_document.call_count,
            reads_after_first_search,
        )

    def test_context_pins_only_the_role_guide_and_collapses_directories(self) -> None:
        result = self.library.get_lore_context(role="responder")

        self.assertIn("RESPONDER.md)\nResolve the eclipse scene immediately.", result)
        self.assertNotIn("PLANNER.md", result)
        self.assertNotIn("Secret faction", result)
        self.assertIn("read_premise.txt", result)
        self.assertNotIn("An eclipse hangs over Eldoria.", result)
        self.assertIn("history/ (directory)", result)
        self.assertIn("bestiary.txt", result)
        self.assertNotIn("history/first_age.txt", result)

    def test_role_guides_are_isolated_in_reads_listings_and_searches(self) -> None:
        for role, own, others in (
            ("responder", "RESPONDER.md", ("PLANNER.md", "RECORDER.md", "GAME.md")),
            ("planner", "PLANNER.md", ("RESPONDER.md", "RECORDER.md", "GAME.md")),
            ("recorder", "RECORDER.md", ("RESPONDER.md", "PLANNER.md", "GAME.md")),
            ("game", "GAME.md", ("RESPONDER.md", "PLANNER.md", "RECORDER.md")),
        ):
            with self.subTest(role=role):
                self.assertIn(self.contents[own], self.library.get_lore_context(role=role))
                self.assertIn(own, self.library.read_lore(role=role))
                self.assertIn(self.contents[own], self.library.read_lore(own, role=role))
                for other in others:
                    self.assertNotIn(other, self.library.get_lore_context(role=role))
                    self.assertNotIn(other, self.library.read_lore(role=role))
                    for path in (other, other.lower(), f"history/../{other}", f"history\\..\\{other}"):
                        self.assertIn("private", self.library.read_lore(path, role=role))
        self.assertNotIn("PLANNER.md", self.library.search_lore("Secret faction priorities"))
        self.assertNotIn("RESPONDER.md", self.library.search_lore("Resolve eclipse"))
        self.assertNotIn("RECORDER.md", self.library.search_lore("committed game state"))
        self.assertNotIn("GAME.md", self.library.search_lore("dramatic captures"))

    def test_pinned_guide_is_complete_even_with_large_catalog(self) -> None:
        self.contents["PLANNER.md"] = "complete guide " * 100
        with (
            patch("components.lore_library.MAX_LORE_DOCUMENT_CONTEXT_CHARS", 5),
            patch("components.lore_library.MAX_LORE_DOCUMENTS_LISTED", 1),
        ):
            self.assertIn(self.contents["PLANNER.md"], self.library.get_lore_context(role="planner"))

    def test_repeated_reads_and_searches_have_no_consumer_budget(self) -> None:
        for _ in range(5):
            self.assertIn("Shadow beasts", self.library.read_lore("bestiary.txt"))
            self.assertIn("history/first_age.txt", self.library.search_lore("starblade"))

        self.assertFalse(hasattr(self.library, "deep_read_lore"))
        self.assertFalse(hasattr(self.library, "deep_search_lore"))
        self.assertFalse(hasattr(self.library, "reset_lore_call_counts"))

    def test_okf_frontmatter_parsing_and_validation(self) -> None:
        from components.lore_library import parse_okf_frontmatter

        # Minimal valid OKF frontmatter (type only)
        fm, body = parse_okf_frontmatter("---\ntype: Concept\n---\n# Title\nBody text.")
        self.assertIsNotNone(fm)
        assert fm is not None
        self.assertEqual(fm.type, "Concept")
        self.assertIsNone(fm.title)
        self.assertEqual(body, "# Title\nBody text.")

        # Full OKF fields + unknown extra field tolerated
        full_doc = (
            "---\n"
            "type: Character\n"
            "title: The Caretaker\n"
            "description: Cloaked archivist of the library.\n"
            "resource: references/the_caretaker.jpg\n"
            "tags:\n"
            "  - archivist\n"
            "  - checkers\n"
            "status: active\n"
            "custom_okf_field: preserved\n"
            "---\n"
            "Body paragraph.\n"
        )
        fm, body = parse_okf_frontmatter(full_doc)
        assert fm is not None
        self.assertEqual(fm.type, "Character")
        self.assertEqual(fm.title, "The Caretaker")
        self.assertEqual(fm.description, "Cloaked archivist of the library.")
        self.assertEqual(fm.resource, "references/the_caretaker.jpg")
        self.assertEqual(fm.tags, ("archivist", "checkers"))
        self.assertEqual(fm.status, "active")
        self.assertEqual(body, "Body paragraph.\n")
        self.assertEqual(
            fm.format_for_selector(),
            "[Character] The Caretaker — Cloaked archivist of the library. (tags: archivist, checkers)",
        )

        # No frontmatter returns (None, content)
        plain_fm, plain_body = parse_okf_frontmatter("Just plain text.")
        self.assertIsNone(plain_fm)
        self.assertEqual(plain_body, "Just plain text.")

        # Empty frontmatter block raises ValueError
        with self.assertRaises(ValueError):
            parse_okf_frontmatter("---\n---\nBody.")

        # Missing required 'type' field raises ValueError
        with self.assertRaises(ValueError):
            parse_okf_frontmatter("---\ntitle: Missing Type\n---\nBody.")

    def test_tfidf_indexes_body_only_and_preserves_frontmatter_metadata(self) -> None:
        self.documents.append("characters/caretaker.md")
        self.contents["characters/caretaker.md"] = (
            "---\n"
            "type: Character\n"
            "title: Porcelain Archivist\n"
            "description: Keeper of origami lantern vaults.\n"
            "tags:\n"
            "  - checkers\n"
            "  - curator\n"
            "custom_note: starlight\n"
            "---\n"
            "Walks quietly beneath vaulted mahogany shelves."
        )
        self.library.clear_lore_cache()

        # Frontmatter-only terms (standard and custom) must not be indexed by TF-IDF
        self.assertEqual(self.library.match_lore("origami curator", limit=3), [])
        self.assertEqual(self.library.match_lore("starlight", limit=3), [])
        self.assertIn(
            "No matching lore documents found",
            self.library.search_lore("origami"),
        )

        # Body terms are indexed, and frontmatter metadata is preserved on the match
        matches = self.library.match_lore("mahogany shelves", limit=3)
        self.assertEqual(matches[0].document, "characters/caretaker.md")
        self.assertIsNotNone(matches[0].frontmatter)
        assert matches[0].frontmatter is not None
        self.assertEqual(matches[0].frontmatter.type, "Character")
        # Snippet must come from body, not raw YAML frontmatter
        self.assertNotIn("---", matches[0].snippet)
        self.assertIn("Walks quietly", matches[0].snippet)

        # search_lore output includes frontmatter summary when matched on body
        search_output = self.library.search_lore("mahogany")
        self.assertIn("[Character] Porcelain Archivist", search_output)
        self.assertIn("(tags: checkers, curator)", search_output)

        # format_candidate_summary uses cached frontmatter
        self.assertEqual(
            self.library.format_candidate_summary("characters/caretaker.md"),
            "- characters/caretaker.md: [Character] Porcelain Archivist — Keeper of origami lantern vaults. (tags: checkers, curator)",
        )
        self.assertEqual(
            self.library.format_candidate_summary("bestiary.txt"),
            "- bestiary.txt",
        )

    def test_read_lore_and_pinned_context_strip_okf_frontmatter(self) -> None:
        self.documents.append("characters/caretaker.md")
        self.contents["characters/caretaker.md"] = (
            "---\n"
            "type: Character\n"
            "title: Porcelain Archivist\n"
            "description: Secret frontmatter description.\n"
            "tags:\n"
            "  - hidden-tag\n"
            "---\n"
            "Body-only character lore."
        )
        self.contents["PLANNER.md"] = (
            "---\n"
            "type: Guide\n"
            "title: Planner Guide\n"
            "tags:\n"
            "  - planner-tag\n"
            "---\n"
            "Planner body instructions."
        )
        self.library.clear_lore_cache()

        read_result = self.library.read_lore("characters/caretaker.md")
        self.assertIn("Body-only character lore.", read_result)
        self.assertNotIn("---", read_result)
        self.assertNotIn("type: Character", read_result)
        self.assertNotIn("hidden-tag", read_result)
        self.assertNotIn("Secret frontmatter description.", read_result)

        context_result = self.library.get_lore_context(role="planner")
        self.assertIn("Planner body instructions.", context_result)
        self.assertNotIn("---", context_result)
        self.assertNotIn("type: Guide", context_result)
        self.assertNotIn("planner-tag", context_result)

    def test_example_adventure_lore_files_have_valid_okf_frontmatter(self) -> None:
        from pathlib import Path
        from components.lore_library import ROLE_FILENAMES, parse_okf_frontmatter

        lore_root = Path(__file__).resolve().parent.parent / "adventures" / "example_adventure" / "lore"
        non_role_files = [
            path for path in sorted(lore_root.rglob("*"))
            if path.is_file() and path.name.casefold() not in ROLE_FILENAMES
        ]
        self.assertGreaterEqual(len(non_role_files), 2)
        for path in non_role_files:
            self.assertEqual(path.suffix, ".md", f"Expected markdown lore file: {path}")
            fm, body = parse_okf_frontmatter(path.read_text(encoding="utf-8"))
            self.assertIsNotNone(fm, f"Missing OKF frontmatter in {path}")
            assert fm is not None
            self.assertTrue(fm.type)
            self.assertTrue(body.strip())


if __name__ == "__main__":
    unittest.main()
