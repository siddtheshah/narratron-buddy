import base64
import json
from io import BytesIO
from unittest.mock import patch

import pytest
from PIL import Image

from providers.gemini_nano_banana_layered_provider import GeminiNanoBananaLayeredProvider
from providers.image_provider import ImageProviderError
from providers.layered_image_provider import LayeredImageRequest


def _png(alpha: int) -> bytes:
    image = Image.new("RGBA", (2, 2), (25, 50, 75, alpha))
    image.putpixel((1, 1), (25, 50, 75, 255))
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def test_decomposes_all_model_output_images_in_order() -> None:
    layers = [_png(255), _png(0), _png(128)]
    blocks = [{"type": "image", "data": base64.b64encode(layer).decode("ascii")} for layer in layers]
    response = {
        "id": "split-123",
        "status": "completed",
        "steps": [
            {"type": "thought", "content": [blocks[2]]},
            {"type": "model_output", "content": [{"type": "text", "text": "Layers"}, blocks[0]]},
            {"type": "model_output", "content": blocks[1:]},
        ],
        "usage": {"total_output_tokens": 3360},
    }
    request = LayeredImageRequest(
        _png(255), "image/png", "background: forest\nsubject: fox\nforeground: leaves", 3,
        aspect_ratio="16:9",
    )
    with patch("providers.gemini_nano_banana_layered_provider.urlopen") as open_url:
        open_url.return_value.__enter__.return_value.read.return_value = json.dumps(response).encode("utf-8")
        result = GeminiNanoBananaLayeredProvider("test-key").decompose(request)

    sent_request = open_url.call_args.args[0]
    payload = json.loads(sent_request.data)
    assert sent_request.full_url.endswith("/v1beta/interactions")
    assert sent_request.get_header("Api-revision") == "2026-05-20"
    assert open_url.call_args.kwargs["timeout"] >= 300
    assert payload["model"] == "gemini-nano-banana-3"
    assert base64.b64decode(payload["input"][0]["data"]) == request.image_bytes
    assert "exactly 3" in payload["input"][1]["text"]
    assert "foreground: leaves" in payload["input"][1]["text"]
    assert payload["response_format"] == {
        "type": "image", "mime_type": "image/png", "image_size": "1K", "aspect_ratio": "16:9",
    }
    assert result.request_id == "split-123"
    assert result.usage == {"total_output_tokens": 3360}
    assert result.images == [(layer, "image/png") for layer in layers]


def test_layer_count_mismatch_fails_before_assigning_layers_to_plan() -> None:
    with patch("providers.gemini_nano_banana_layered_provider.urlopen") as open_url:
        open_url.return_value.__enter__.return_value.read.return_value = b'{"id":"split-123","steps":[]}'
        with pytest.raises(ImageProviderError, match="returned 0 images for a 3-layer plan"):
            GeminiNanoBananaLayeredProvider("test-key").decompose(
                LayeredImageRequest(_png(255), "image/png", "scene", 3)
            )
