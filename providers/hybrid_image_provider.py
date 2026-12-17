"""Prompt-aware image provider with a narrow FLUX.3 Klein fast path."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

from providers.image_provider import ImageGenerationRequest, ImageGenerationResult, ImageProvider, ImageReference
from providers.local_image_prompt_classifier import HybridImageClassifier

logger = logging.getLogger(__name__)
LOG_PREFIX = "[HybridImageProvider]"


class ImageClassifierResponse(BaseModel):
    """Structured response schema for image routing classifier."""

    route_to_fallback: bool = Field(
        default=True,
        description="Whether to route the prompt to the fallback provider (Gemini).",
    )
    scene_type: Literal["pure_environment", "single_character", "complex"] = Field(
        default="complex",
        description="Scene classification: 'pure_environment', 'single_character', or 'complex'.",
    )
    reasons: list[str] = Field(
        default_factory=list,
        description=(
            "Reasons for routing to fallback: text_rendering, creature_object_interaction, "
            "multiple_subjects, or character_and_scene_references."
        ),
    )
    ambiguous_terms: list[str] = Field(
        default_factory=list,
        description="Always empty; retained for compatibility with existing routing metadata.",
    )


CLASSIFIER_INSTRUCTIONS = """Classify this image-generation prompt for routing.

FLUX is the exception, not the default. Set route_to_fallback=false only for a
pure environment with no characters or a scene with exactly one
character that avoids the following:

1. readable text in scene
2. multiple creatures in the scene.
3. creatures manipulating objects through touch.

If any of these apply, set route_to_fallback=true and
scene_type="complex". You MUST set a reason if rerouting.
"""


class HybridImageProvider(ImageProvider):
    """Use FAL FLUX.3 Klein for simple scenes; send complex scenes to Gemini."""

    id = "hybrid-flux-gemini"
    display_name = "FLUX.3 Klein + Gemini router"

    def __init__(
        self,
        primary: ImageProvider,
        fallback: ImageProvider,
        text_provider: Any | None = None,
    ):
        self.primary = primary
        self.fallback = fallback
        self.model = f"{primary.model} → {fallback.model}"
        # Kept as an ignored compatibility argument for callers that still pass
        # a text provider. Routing must never make a remote classifier call.
        self.classifier = HybridImageClassifier()

        logger.debug(
            "%s Initialized (primary=%s, fallback=%s, text_provider=%s)",
            LOG_PREFIX,
            primary.id,
            fallback.id,
            self.classifier.model,
        )

    def _generate(self, request: ImageGenerationRequest) -> ImageGenerationResult:
        prompt_preview = request.prompt[:120].replace("\n", " ")
        logger.info(
            "%s generate() called: prompt='%s', references=%d, aspect_ratio=%s",
            LOG_PREFIX,
            prompt_preview,
            len(request.references) if request.references else 0,
            request.aspect_ratio,
        )
        # FLUX.3 Klein handles single-type references, but combining a character
        # reference with a scene reference is routed to Gemini for better compositing.
        if self._has_character_and_scene_references(request.references):
            decision: dict[str, Any] = {
                "route_to_fallback": True,
                "scene_type": "complex",
                "reasons": ["character_and_scene_references"],
                "ambiguous_terms": [],
                "classifier_failed": False,
            }
        else:
            decision = self._classify(request.prompt)
        selected = self.fallback if decision["route_to_fallback"] else self.primary
        logger.info(
            "%s Routing decision: selected='%s' (fallback=%s, scene_type=%s, reasons=%s, ambiguous_terms=%s, classifier_failed=%s)",
            LOG_PREFIX,
            selected.id,
            decision["route_to_fallback"],
            decision["scene_type"],
            decision["reasons"],
            decision["ambiguous_terms"],
            decision["classifier_failed"],
        )
        logger.debug("%s Delegating generation to provider '%s' (model='%s')", LOG_PREFIX, selected.id, selected.model)
        result = selected.generate(request)
        logger.info(
            "%s Generation completed via provider '%s' (model='%s', mime_type=%s, bytes=%d)",
            LOG_PREFIX,
            selected.id,
            result.model,
            result.mime_type,
            len(result.image_bytes) if result.image_bytes else 0,
        )
        usage = dict(result.usage)
        usage["routing"] = {
            "classifier_model": self.classifier.model,
            "selected_provider": selected.id,
            "route_to_fallback": decision["route_to_fallback"],
            "reasons": decision["reasons"],
            "ambiguous_terms": decision["ambiguous_terms"],
            "classifier_failed": decision["classifier_failed"],
            "scene_type": decision["scene_type"],
        }
        return ImageGenerationResult(
            image_bytes=result.image_bytes,
            mime_type=result.mime_type,
            provider=self.id,
            model=result.model,
            request_id=result.request_id,
            usage=usage,
        )

    @staticmethod
    def _has_character_and_scene_references(references: Sequence[ImageReference]) -> bool:
        has_character = any(ref.kind == "character" for ref in references)
        has_scene = any(ref.kind == "scene" for ref in references)
        return has_character and has_scene

    def _classify(self, prompt: str) -> dict[str, Any]:
        prompt_preview = prompt[:100].replace("\n", " ")
        logger.debug("%s Classifying prompt for routing: '%s'", LOG_PREFIX, prompt_preview)
        decision = self.classifier.classify(prompt)
        logger.debug("%s Local classifier decision: %s", LOG_PREFIX, decision)
        return decision

