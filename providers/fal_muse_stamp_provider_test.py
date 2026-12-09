from io import BytesIO
from unittest.mock import create_autospec

from PIL import Image, ImageDraw
import pytest

from providers.fal_muse_image_provider import FalMuseImageProvider
from providers.fal_muse_stamp_provider import FalMuseStampProvider
from providers.image_provider import ImageGenerationResult, ImageProviderError, ImageReference


def _source_result(image: Image.Image, model: str) -> ImageGenerationResult:
    with BytesIO() as source:
        image.save(source, "PNG")
        return ImageGenerationResult(source.getvalue(), "image/png", "fal-muse", model, request_id="fal-request")


def test_muse_stamp_preserves_holes_and_soft_edges_inside_the_hull() -> None:
    background = (247, 8, 247)
    source = Image.new("RGB", (1024, 1024), background)
    draw = ImageDraw.Draw(source)
    draw.rectangle((300, 300, 724, 724), fill="navy")
    draw.rectangle((450, 450, 574, 574), fill=background)
    draw.point((298, 500), fill=(247, 54, 247))
    draw.point((200, 200), fill=(247, 54, 247))
    image_provider = create_autospec(FalMuseImageProvider, instance=True)
    image_provider.generate_source.return_value = _source_result(source, FalMuseImageProvider.edit_model)
    references = [ImageReference("token.png", b"token", "image/png")]

    result = FalMuseStampProvider(image_provider).generate("A blue square ring", references)

    request = image_provider.generate_source.call_args.args[0]
    assert request.prompt.startswith("A blue square ring")
    assert "#FF00FF" in request.prompt
    assert "convex hull" in request.prompt
    assert request.aspect_ratio == "1:1"
    assert request.background == "opaque"
    assert request.references == references
    assert result.mime_type == "image/webp"
    assert result.model == FalMuseImageProvider.edit_model
    assert result.request_id == "fal-request"
    with Image.open(BytesIO(result.image_bytes)) as stamp:
        assert stamp.format == "WEBP"
        assert stamp.size == (1024, 1024)
        alpha = stamp.getchannel("A")
        assert alpha.getpixel((0, 0)) == 0
        assert alpha.getpixel((512, 512)) == 0
        assert alpha.getpixel((375, 512)) == 255
        assert 0 < alpha.getpixel((298, 500)) < 255
        assert alpha.getpixel((200, 200)) == 0


@pytest.mark.parametrize(("color", "error"), [("ivory", "border"), ("magenta", "foreground")])
def test_muse_stamp_rejects_unkeyable_images(color: str, error: str) -> None:
    image_provider = create_autospec(FalMuseImageProvider, instance=True)
    source = Image.new("RGB", (64, 64), color)
    image_provider.generate_source.return_value = _source_result(source, FalMuseImageProvider.model)
    with pytest.raises(ImageProviderError, match=error):
        FalMuseStampProvider(image_provider).generate("A token", [])
