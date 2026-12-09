import base64
from io import BytesIO
import json
from unittest.mock import patch

from PIL import Image
import pytest

from providers.fal_muse_image_provider import FalMuseImageProvider
from providers.image_provider import ImageGenerationRequest, ImageProviderError, ImageReference


@pytest.mark.parametrize("with_reference", [False, True])
def test_muse_selects_endpoint_and_returns_webp(with_reference: bool) -> None:
    references = [ImageReference("owl.jpg", b"owl", "image/jpeg")] if with_reference else []
    endpoint = "meta/muse-image/edit" if with_reference else "meta/muse-image/text-to-image"
    buffer = BytesIO()
    Image.new("RGB", (20, 12), "orange").save(buffer, "PNG")
    source = base64.b64encode(buffer.getvalue()).decode("ascii")

    with patch("providers.fal_muse_image_provider.urlopen") as open_url:
        response = open_url.return_value.__enter__.return_value
        response.read.return_value = json.dumps({"images": [{"url": f"data:image/png;base64,{source}"}]}).encode()
        response.headers = {"x-fal-request-id": "fal-request"}
        result = FalMuseImageProvider("test-key").generate(
            ImageGenerationRequest(prompt="An owl", references=references, width=20, height=12),
        )

    open_url.assert_called_once()
    http_request = open_url.call_args.args[0]
    assert http_request.full_url == f"https://fal.run/{endpoint}"
    assert http_request.get_header("Authorization") == "Key test-key"
    expected = {
        "prompt": "An owl", "aspect_ratio": "20:12", "num_images": 1, "output_format": "png", "sync_mode": True,
    }
    if with_reference:
        expected["image_urls"] = ["data:image/jpeg;base64,b3ds"]
    assert json.loads(http_request.data) == expected
    assert result.model == endpoint
    assert result.request_id == "fal-request"
    assert result.mime_type == "image/webp"
    with Image.open(BytesIO(result.image_bytes)) as image:
        assert image.format == "WEBP"
        assert image.size == (20, 12)


def test_muse_rejects_transparent_requests_before_calling_fal() -> None:
    with (
        patch("providers.fal_muse_image_provider.urlopen") as open_url,
        pytest.raises(ImageProviderError, match="transparent"),
    ):
        FalMuseImageProvider("test-key").generate(ImageGenerationRequest(prompt="An owl", background="transparent"))
    open_url.assert_not_called()
