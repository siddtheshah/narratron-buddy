"""Unit tests for natural-language theater.yaml updates and validation."""

from __future__ import annotations

import json
import pytest
import yaml

from providers.text_response_provider import (
    TextResponseProvider,
    TextResponseRequest,
    TextResponseResult,
)
from services.theater_config_updater import (
    TheaterConfigLLMResponse,
    TheaterConfigUpdateError,
    TheaterConfigUpdater,
    diff_config_mappings,
    load_reference_config_yaml,
    parse_theater_config_yaml,
    validate_theater_config_mapping,
)


def test_config_reference_includes_example_only_avatar_options() -> None:
    reference = parse_theater_config_yaml(load_reference_config_yaml())
    avatar = reference["avatar"]
    assert "enabled" in avatar
    assert "package" in avatar


class FakeTextResponseProvider(TextResponseProvider):
    id = "fake-text"
    display_name = "Fake Text"
    model = "fake-model"

    def __init__(self, response_text: str, parsed: TheaterConfigLLMResponse | None = None) -> None:
        self._response_text = response_text
        self._parsed = parsed
        self.last_request: TextResponseRequest | None = None

    def generate(self, request: TextResponseRequest) -> TextResponseResult:
        self.last_request = request
        return TextResponseResult(
            text=self._response_text,
            provider=self.id,
            model=self.model,
            parsed=self._parsed,
        )


BASELINE_YAML = """live_agent:
  special_instructions: Be playful.
visuals:
  cycle_length: 8
  style: charming
  safety_reduction: false
story_planning:
  adventure_mode: false
  character_voicing: false
"""


def test_propose_update_applies_valid_changes_and_computes_diff() -> None:
    updated_yaml = """live_agent:
  special_instructions: Be eerie and ominous.
visuals:
  cycle_length: 12
  style: gothic watercolor
  safety_reduction: false
story_planning:
  adventure_mode: true
  character_voicing: true
"""
    proposal = TheaterConfigLLMResponse(
        summary="Switched to gothic watercolor visuals, eerie instructions, and enabled adventure mode with character voicing.",
        updated_yaml=updated_yaml,
    )
    provider = FakeTextResponseProvider(proposal.model_dump_json(), parsed=proposal)
    updater = TheaterConfigUpdater(text_provider=provider, reference_yaml=load_reference_config_yaml())

    result = updater.propose_update(
        BASELINE_YAML,
        "Make the visuals gothic watercolor, lengthen cycle to 12s, make the narrator eerie, and turn on adventure mode with character voicing.",
    )

    assert result.changed is True
    assert "gothic watercolor" in result.summary
    parsed = yaml.safe_load(result.config_yaml)
    assert parsed["visuals"]["style"] == "gothic watercolor"
    assert parsed["visuals"]["cycle_length"] == 12
    assert parsed["story_planning"]["adventure_mode"] is True
    assert parsed["story_planning"]["character_voicing"] is True

    changed_paths = {change.path: (change.old_value, change.new_value) for change in result.changes}
    assert changed_paths == {
        "live_agent.special_instructions": ("Be playful.", "Be eerie and ominous."),
        "visuals.cycle_length": (8, 12),
        "visuals.style": ("charming", "gothic watercolor"),
        "story_planning.adventure_mode": (False, True),
        "story_planning.character_voicing": (False, True),
    }
    assert provider.last_request is not None
    assert "theater.yaml" in (provider.last_request.system_instruction or "")


def test_propose_update_parses_json_text_when_parsed_is_none() -> None:
    updated_yaml = """live_agent:
  special_instructions: Be playful.
visuals:
  cycle_length: 8
  style: noir ink
  safety_reduction: false
story_planning:
  adventure_mode: false
  character_voicing: false
"""
    payload = json.dumps({"summary": "Updated visual style to noir ink.", "updated_yaml": updated_yaml})
    provider = FakeTextResponseProvider(payload, parsed=None)
    updater = TheaterConfigUpdater(text_provider=provider, reference_yaml=load_reference_config_yaml())

    result = updater.propose_update(BASELINE_YAML, "Use noir ink visual style")

    assert result.changed is True
    assert len(result.changes) == 1
    assert result.changes[0].path == "visuals.style"
    assert result.changes[0].new_value == "noir ink"


def test_propose_update_returns_unchanged_when_no_diff() -> None:
    proposal = TheaterConfigLLMResponse(
        summary="Character voicing is already off; no changes were made.",
        updated_yaml=BASELINE_YAML,
    )
    provider = FakeTextResponseProvider(proposal.model_dump_json(), parsed=proposal)
    updater = TheaterConfigUpdater(text_provider=provider, reference_yaml=load_reference_config_yaml())

    result = updater.propose_update(BASELINE_YAML, "Turn off character voicing")

    assert result.changed is False
    assert result.changes == []


def test_propose_update_rejects_empty_prompt() -> None:
    provider = FakeTextResponseProvider("{}")
    updater = TheaterConfigUpdater(text_provider=provider, reference_yaml="")

    with pytest.raises(TheaterConfigUpdateError, match="cannot be empty"):
        updater.propose_update(BASELINE_YAML, "   ")


def test_propose_update_rejects_invalid_yaml() -> None:
    proposal = TheaterConfigLLMResponse(
        summary="Broken YAML",
        updated_yaml="visuals: [unclosed",
    )
    provider = FakeTextResponseProvider(proposal.model_dump_json(), parsed=proposal)
    updater = TheaterConfigUpdater(text_provider=provider, reference_yaml="")

    with pytest.raises(TheaterConfigUpdateError, match="Invalid YAML syntax"):
        updater.propose_update(BASELINE_YAML, "Break it")


def test_validate_rejects_unknown_and_operational_keys() -> None:
    with pytest.raises(TheaterConfigUpdateError, match="Unknown theater configuration key: 'visuals.art_style'"):
        validate_theater_config_mapping({"visuals": {"art_style": "oil painting"}})

    with pytest.raises(TheaterConfigUpdateError, match="Unknown theater configuration key: 'live_agent.provider'"):
        validate_theater_config_mapping({"live_agent": {"provider": "openai"}})

    with pytest.raises(TheaterConfigUpdateError, match="Unknown theater configuration key: 'speech.narration_voicing'"):
        validate_theater_config_mapping({"speech": {"narration_voicing": True}})

    assert validate_theater_config_mapping({"story_planning": {"narration_voicing": True}}) == {
        "story_planning": {"narration_voicing": True}
    }

    with pytest.raises(TheaterConfigUpdateError, match="Operational setting 'gcloud'"):
        validate_theater_config_mapping({"gcloud": {"project_id": "evil"}})


def test_validate_rejects_invalid_types_and_ranges() -> None:
    with pytest.raises(TheaterConfigUpdateError, match="must be a number, not a boolean"):
        validate_theater_config_mapping({"visuals": {"cycle_length": True}})

    with pytest.raises(TheaterConfigUpdateError, match="visuals.cycle_length"):
        validate_theater_config_mapping({"visuals": {"cycle_length": -5}})

    with pytest.raises(TheaterConfigUpdateError, match="animation.forced_technique"):
        validate_theater_config_mapping({"animation": {"forced_technique": "3d_hologram"}})


def test_validate_preserves_untouched_legacy_keys() -> None:
    previous = {
        "legacy_flag": True,
        "visuals": {"style": "charming", "legacy_sub": "keep"},
    }
    updated = {
        "legacy_flag": True,
        "visuals": {"style": "painterly", "legacy_sub": "keep"},
    }
    validated = validate_theater_config_mapping(updated, previous=previous)
    assert validated == updated

    # Modifying an unknown legacy key is rejected.
    with pytest.raises(TheaterConfigUpdateError, match="Unknown theater configuration key: 'legacy_flag'"):
        validate_theater_config_mapping(
            {"legacy_flag": False, "visuals": {"style": "painterly"}},
            previous=previous,
        )


def test_diff_config_mappings_handles_nested_add_remove_change() -> None:
    before = {"visuals": {"style": "a", "cycle_length": 8}, "starting_image": "x.webp"}
    after = {"visuals": {"style": "b", "cycle_length": 8, "safety_reduction": True}}

    changes = diff_config_mappings(before, after)
    assert [(c.path, c.old_value, c.new_value) for c in changes] == [
        ("visuals.style", "a", "b"),
        ("visuals.safety_reduction", None, True),
        ("starting_image", "x.webp", None),
    ]
