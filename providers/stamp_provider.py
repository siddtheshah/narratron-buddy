"""Provider contract for generating a single transparent canvas stamp."""

from abc import ABC, abstractmethod
from collections.abc import Sequence

from providers.image_provider import ImageGenerationRequest, ImageGenerationResult, ImageProvider, ImageReference


class StampProvider(ABC):
    @abstractmethod
    def generate(self, prompt: str, references: Sequence[ImageReference]) -> ImageGenerationResult:
        """Generate a square stamp with alpha transparency."""


class TransparentImageStampProvider(StampProvider):
    """Create stamps with an image provider that supports native transparency."""

    def __init__(self, image_provider: ImageProvider) -> None:
        self._image_provider = image_provider

    def generate(self, prompt: str, references: Sequence[ImageReference]) -> ImageGenerationResult:
        prompt += (
            "\nCreate a single movable canvas stamp / tabletop token. "
            "Isolate the subject on a fully transparent background with real alpha transparency. "
            "Center the entire subject within a square frame, leaving a small clear margin; "
            "do not crop limbs or accessories. No scenery, ground plane, border, lettering, "
            "drop shadow, solid background, or checkerboard pattern."
        )
        return self._image_provider.generate(ImageGenerationRequest(
            prompt=prompt, references=references, aspect_ratio="1:1", background="transparent",
        ))
