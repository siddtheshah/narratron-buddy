"""Meta Muse Image generation and editing through FAL."""

import base64
from binascii import Error as Base64Error
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pydantic import BaseModel, Field, ValidationError

from providers.image_provider import (
    ImageGenerationRequest,
    ImageGenerationResult,
    ImageProvider,
    ImageProviderError,
)


class _FalImage(BaseModel):
    url: str


class _FalResponse(BaseModel):
    images: list[_FalImage] = Field(default_factory=list)


class FalMuseImageProvider(ImageProvider):
    id = "fal-muse"
    display_name = "Meta Muse Image (FAL)"
    model = "meta/muse-image/text-to-image"
    edit_model = "meta/muse-image/edit"
    reference_limit = 10

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def _generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        return self.generate_source(request)

    def generate_source(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        """Fetch the original PNG for callers that need lossless pixel processing."""
        if request.background == "transparent":
            raise ImageProviderError("Muse Image does not generate transparent images.")
        if len(request.references) > self.reference_limit:
            raise ImageProviderError("Muse Image accepts at most ten reference images.")

        endpoint = self.edit_model if request.references else self.model
        aspect_ratio = (
            f"{request.width}:{request.height}"
            if request.width and request.height
            else request.resolved_aspect_ratio
        )
        payload: dict[str, str | int | bool | list[str]] = {
            "prompt": request.prompt,
            "aspect_ratio": aspect_ratio,
            "num_images": request.count,
            "output_format": "png",
            "sync_mode": True,
        }
        if request.references:
            payload["image_urls"] = [
                f"data:{reference.mime_type};base64,{base64.b64encode(reference.data).decode('ascii')}"
                for reference in request.references
            ]

        http_request = Request(
            f"https://fal.run/{endpoint}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Key {self._api_key}", "Content-Type": "application/json"},
        )
        try:
            with urlopen(http_request, timeout=180) as response:
                result = _FalResponse.model_validate_json(response.read())
                request_id = response.headers.get("x-fal-request-id")
        except HTTPError as error:
            raise ImageProviderError(f"FAL Muse Image request failed (HTTP {error.code}).") from error
        except (URLError, OSError, ValidationError) as error:
            raise ImageProviderError("FAL Muse Image request failed or returned an invalid response.") from error

        if not result.images or not result.images[0].url:
            raise ImageProviderError("FAL Muse Image returned no generated image URL.")
        return ImageGenerationResult(
            image_bytes=self._read_image(result.images[0].url),
            mime_type="image/png",
            provider=self.id,
            model=endpoint,
            request_id=request_id,
        )

    @staticmethod
    def _read_image(url: str) -> bytes:
        prefix = "data:image/png;base64,"
        if url.startswith(prefix):
            try:
                return base64.b64decode(url.removeprefix(prefix), validate=True)
            except Base64Error as error:
                raise ImageProviderError("FAL Muse Image returned invalid image data.") from error
        if url.startswith("https://"):
            try:
                with urlopen(url, timeout=45) as response:
                    return response.read()
            except OSError as error:
                raise ImageProviderError("Unable to download the generated Muse image.") from error
        raise ImageProviderError("FAL Muse Image returned an unsupported image URL.")
