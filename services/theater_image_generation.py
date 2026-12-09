"""Quality-focused asset generation, separate from live canvas image routing."""

from pathlib import Path
from typing import Literal

from pydantic import JsonValue, TypeAdapter
import yaml

from providers.image_provider import ImageGenerationRequest, ImageGenerationResult, ImageReference
from providers.registry import get_image_provider
from utils.config_loader import apply_app_config


def generate_theater_image(
    root: Path | None, *, kind: Literal["reference", "stamp", "character", "scene"], prompt: str,
    references: list[ImageReference],
    preset_instructions: str | None = None,
) -> ImageGenerationResult:
    # Personal stamps use application model settings, without a theater or configured style.
    config = yaml.safe_load((root / "theater.yaml").read_text(encoding="utf-8")) if root is not None else {}
    settings = TypeAdapter(dict[str, JsonValue]).validate_python(apply_app_config(config or {}))
    visuals = TypeAdapter(dict[str, JsonValue]).validate_python(settings.get("visuals") or {})
    style = str(visuals.get("style") or "").strip()
    if style and root is not None:
        prompt += f"\nStyle: {style}"
    if preset_instructions:
        prompt += (
            "\nFollow the scene preset requirements below. Apply the theater's visual style "
            "only where it is compatible with those requirements.\n"
            f"{preset_instructions}"
        )
    if kind == "stamp":
        prompt += (
            "\nCreate a single movable canvas stamp / tabletop token. "
            "Isolate the subject on a fully transparent background with real alpha transparency. "
            "Center the entire subject within a square frame, leaving a small clear margin; "
            "do not crop limbs or accessories. No scenery, ground plane, border, lettering, "
            "drop shadow, solid background, or checkerboard pattern."
        )
        request = ImageGenerationRequest(
            prompt=prompt, references=references, aspect_ratio="1:1", background="transparent",
        )
    elif kind == "character":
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
    stamp_model = str(visuals.get("stamp_model") or "").strip() if kind == "stamp" else ""
    reference_model = str(visuals.get("reference_model") or "").strip()
    if stamp_model:
        provider_id = stamp_model
        options = visuals.get("stamp_model_options") or {}
    elif reference_model:
        provider_id = reference_model
        options = visuals.get("reference_model_options") or {}
    else:
        provider_id = str(visuals.get("model") or "openai-gpt-image-flare").strip()
        options = visuals.get("model_options") or {}
    provider_options = TypeAdapter(dict[str, JsonValue]).validate_python(options)
    return get_image_provider(provider_id, provider_options).generate(request)
