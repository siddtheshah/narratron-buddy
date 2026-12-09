"""Quality-focused asset generation, separate from live canvas image routing."""

from pathlib import Path
from typing import Literal

from pydantic import JsonValue, TypeAdapter
import yaml

from providers.image_provider import ImageGenerationRequest, ImageGenerationResult, ImageReference
from providers.registry import get_image_provider, get_stamp_provider
from utils.config_loader import apply_app_config


def generate_theater_image(
    root: Path, *, kind: Literal["reference", "character", "scene"], prompt: str,
    references: list[ImageReference],
    preset_instructions: str | None = None,
) -> ImageGenerationResult:
    visuals = _load_visuals(root)
    prompt = _with_style(prompt, visuals)
    if preset_instructions:
        prompt += (
            "\nFollow the scene preset requirements below. Apply the theater's visual style "
            "only where it is compatible with those requirements.\n"
            f"{preset_instructions}"
        )
    if kind == "character":
        prompt += (
            "\nSingle-character reference portrait. "
            "Square head-and-shoulders portrait, clear face and silhouette, neutral background, "
            "consistent costume details, no text, no collage."
        )
        request = ImageGenerationRequest(
            prompt=prompt, references=references, aspect_ratio="1:1", background="opaque",
        )
    elif kind == "scene":
        prompt += (
            "\nScenic environment and location reference image. "
            "Establishing shot of the setting or architectural space, rich atmosphere and lighting, "
            "environmental storytelling, no extreme close-up characters, no text, no split-screen."
        )
        request = ImageGenerationRequest(
            prompt=prompt, references=references, aspect_ratio="16:9", background="opaque",
        )
    else:
        request = ImageGenerationRequest(prompt=prompt, references=references, background="opaque")
    provider_id, options = _reference_model(visuals)
    return get_image_provider(provider_id, options).generate(request)


def generate_stamp(root: Path | None, *, prompt: str, references: list[ImageReference]) -> ImageGenerationResult:
    """Generate a theater stamp, or a personal stamp using application settings alone."""
    visuals = _load_visuals(root)
    if root is not None:
        prompt = _with_style(prompt, visuals)
    provider_id = str(visuals.get("stamp_model") or "").strip()
    if provider_id:
        options = TypeAdapter(dict[str, JsonValue]).validate_python(visuals.get("stamp_model_options") or {})
    else:
        provider_id, options = _reference_model(visuals)
    return get_stamp_provider(provider_id, options).generate(prompt, references)


def _load_visuals(root: Path | None) -> dict[str, JsonValue]:
    config = yaml.safe_load((root / "theater.yaml").read_text(encoding="utf-8")) if root is not None else {}
    settings = TypeAdapter(dict[str, JsonValue]).validate_python(apply_app_config(config or {}))
    return TypeAdapter(dict[str, JsonValue]).validate_python(settings.get("visuals") or {})


def _with_style(prompt: str, visuals: dict[str, JsonValue]) -> str:
    style = str(visuals.get("style") or "").strip()
    return f"{prompt}\nStyle: {style}" if style else prompt


def _reference_model(visuals: dict[str, JsonValue]) -> tuple[str, dict[str, JsonValue]]:
    reference_model = str(visuals.get("reference_model") or "").strip()
    if reference_model:
        provider_id = reference_model
        options = visuals.get("reference_model_options") or {}
    else:
        provider_id = str(visuals.get("model") or "openai-gpt-image-flare").strip()
        options = visuals.get("model_options") or {}
    provider_options = TypeAdapter(dict[str, JsonValue]).validate_python(options)
    return provider_id, provider_options
