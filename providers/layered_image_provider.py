"""Shared inputs and outputs for raster image decomposition."""

from dataclasses import dataclass

from pydantic import JsonValue


@dataclass(frozen=True)
class LayeredImageRequest:
    """A source image plus the layer plan used to ground its decomposition."""

    image_bytes: bytes
    mime_type: str
    prompt: str
    num_layers: int
    num_inference_steps: int = 14
    negative_prompt: str = "unclear boundaries, incomplete extractions"
    aspect_ratio: str | None = None


@dataclass(frozen=True)
class LayeredImageResult:
    images: list[tuple[bytes, str]]
    request_id: str | None = None
    usage: dict[str, JsonValue] | None = None
