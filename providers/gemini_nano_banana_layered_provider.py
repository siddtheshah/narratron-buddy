"""Nano Banana 3 raster decomposition via the Gemini Interactions API."""

import base64
import json
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from PIL import Image
from pydantic import BaseModel, Field, JsonValue, ValidationError

from providers.image_provider import ImageProviderError
from providers.layered_image_provider import LayeredImageRequest, LayeredImageResult


class _InteractionContent(BaseModel):
    type: str
    data: str | None = None


class _InteractionStep(BaseModel):
    type: str
    content: list[_InteractionContent] = Field(default_factory=list)


class _Interaction(BaseModel):
    id: str | None = None
    status: str | None = None
    steps: list[_InteractionStep] = Field(default_factory=list)
    usage: dict[str, JsonValue] | None = None


class GeminiNanoBananaLayeredProvider:
    id = "gemini-nano-banana-3"
    model = "gemini-nano-banana-3"

    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    @staticmethod
    def decomposition_prompt(request: LayeredImageRequest) -> str:
        return (
            f"Decompose the source image into exactly {request.num_layers} separate full-canvas "
            "raster PNG layers in the back-to-front order below. Return the opaque inpainted "
            "background first, with all isolated subjects and props removed and the gaps filled. "
            "Return each remaining layer on a transparent canvas at the original position and "
            "scale. Do not crop, recenter, or resize individual elements. Output only the layers, "
            "without a flattened preview.\n\n"
            f"{request.prompt}"
        )

    def decompose(self, request: LayeredImageRequest) -> LayeredImageResult:
        if not request.image_bytes:
            raise ImageProviderError("Nano Banana 3 requires a non-empty source image.")
        if not 3 <= request.num_layers <= 6:
            raise ImageProviderError("Nano Banana 3 layer count must be between 3 and 6.")

        response_format = {"type": "image", "mime_type": "image/png", "image_size": "1K"}
        if request.aspect_ratio:
            response_format["aspect_ratio"] = request.aspect_ratio
        payload = {
            "model": self.model,
            "input": [
                {
                    "type": "image",
                    "mime_type": request.mime_type,
                    "data": base64.b64encode(request.image_bytes).decode("ascii"),
                },
                {"type": "text", "text": self.decomposition_prompt(request)},
            ],
            "generation_config": {"thinking_level": "high"},
            "response_format": response_format,
            "store": False,
        }
        http_request = Request(
            "https://generativelanguage.googleapis.com/v1beta/interactions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "x-goog-api-key": self.api_key,
                "Content-Type": "application/json",
                "Api-Revision": "2026-05-20",
            },
            method="POST",
        )
        try:
            with urlopen(http_request, timeout=360) as response:
                interaction = _Interaction.model_validate_json(response.read())
        except HTTPError as exc:
            detail = exc.read(1000).decode("utf-8", errors="replace")
            raise ImageProviderError(f"Nano Banana 3 request failed ({exc.code}): {detail}") from exc
        except (URLError, TimeoutError) as exc:
            raise ImageProviderError(f"Nano Banana 3 request failed: {exc}") from exc
        except ValidationError as exc:
            raise ImageProviderError("Nano Banana 3 returned an invalid interaction response.") from exc

        if interaction.status not in (None, "completed"):
            raise ImageProviderError(f"Nano Banana 3 interaction {interaction.id} ended with status {interaction.status}.")
        layers = [
            block.data
            for step in interaction.steps
            if step.type == "model_output"
            for block in step.content
            if block.type == "image" and block.data
        ]
        if len(layers) != request.num_layers:
            raise ImageProviderError(
                f"Nano Banana 3 interaction {interaction.id} returned {len(layers)} images "
                f"for a {request.num_layers}-layer plan."
            )

        images: list[tuple[bytes, str]] = []
        canvas_size: tuple[int, int] | None = None
        for index, data in enumerate(layers):
            try:
                png = base64.b64decode(data, validate=True)
                with Image.open(BytesIO(png), formats=["PNG"]) as image:
                    alpha_min, alpha_max = image.convert("RGBA").getchannel("A").getextrema()
                    if canvas_size is None:
                        canvas_size = image.size
                    if image.size != canvas_size:
                        raise ImageProviderError(f"Nano Banana 3 layer {index} does not match the background dimensions.")
                    if index == 0 and alpha_min != 255:
                        raise ImageProviderError("Nano Banana 3 returned a background with transparency.")
                    if index > 0 and (alpha_min == 255 or alpha_max == 0):
                        raise ImageProviderError(f"Nano Banana 3 layer {index} is fully opaque or empty.")
            except (OSError, ValueError) as exc:
                raise ImageProviderError(f"Nano Banana 3 layer {index} is not a valid PNG.") from exc
            images.append((png, "image/png"))
        return LayeredImageResult(images=images, request_id=interaction.id, usage=interaction.usage)
