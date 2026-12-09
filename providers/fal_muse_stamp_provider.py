"""Generate Muse stamps and derive alpha from a flat chroma-key background."""

from collections.abc import Sequence
from dataclasses import replace
from io import BytesIO

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

from providers.fal_muse_image_provider import FalMuseImageProvider
from providers.image_provider import (
    GENERATED_WEBP_QUALITY,
    ImageGenerationRequest,
    ImageGenerationResult,
    ImageProviderError,
    ImageReference,
)
from providers.stamp_provider import StampProvider


_STAMP_SIZE = (1024, 1024)
_KEY_COLOR = "#FF00FF"
_Point = tuple[int, int]


class FalMuseStampProvider(StampProvider):
    def __init__(self, image_provider: FalMuseImageProvider) -> None:
        self._image_provider = image_provider

    def generate(self, prompt: str, references: Sequence[ImageReference]) -> ImageGenerationResult:
        prompt += (
            "\nDraw a single movable canvas stamp / tabletop token. Center the entire subject "
            "within a square frame, leaving a clear margin. Keep all limbs and accessories inside "
            "the frame. Make the silhouette crisp so a close convex hull can surround it. "
            f"Fill the background, including gaps and holes in the silhouette, with perfectly flat magenta {_KEY_COLOR}. "
            "Keep magenta and pink off the subject. Use no scenery, surface, border, lettering, "
            "shadows, gradients, textures, or reflections on the background."
        )
        source = self._image_provider.generate_source(ImageGenerationRequest(
            prompt=prompt, references=references, aspect_ratio="1:1", background="opaque",
        ))
        try:
            with Image.open(BytesIO(source.image_bytes)) as image, BytesIO() as output:
                stamp = _key_background(image)
                stamp.save(output, "WEBP", quality=GENERATED_WEBP_QUALITY, method=6)
                return replace(source, image_bytes=output.getvalue(), mime_type="image/webp")
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
            raise ImageProviderError(f"Unable to extract the Muse stamp: {error}") from error


def _histogram_percentile(histograms: list[list[int]], offset: int, target: float) -> int:
    total = 0
    for value in range(256):
        total += sum(histogram[offset + value] for histogram in histograms)
        if total >= target:
            return value
    raise ValueError("The image border could not be sampled.")


def _half_hull(points: Sequence[_Point]) -> list[_Point]:
    hull: list[_Point] = []
    for point in points:
        while len(hull) >= 2:
            a, b = hull[-2:]
            cross = (b[0] - a[0]) * (point[1] - a[1]) - (b[1] - a[1]) * (point[0] - a[0])
            if cross > 0:
                break
            hull.pop()
        hull.append(point)
    return hull


def _limit_to_hull(alpha: Image.Image) -> Image.Image:
    solid = alpha.point([0] * 245 + [255] * 11)
    # The leftmost and rightmost solid pixels per row are enough to build the convex hull.
    points: set[_Point] = set()
    for y in range(alpha.height):
        bounds = solid.crop((0, y, alpha.width, y + 1)).getbbox()
        if bounds:
            points.update(((bounds[0], y), (bounds[2] - 1, y)))
    ordered = sorted(points)
    hull = _half_hull(ordered)[:-1] + _half_hull(ordered[::-1])[:-1]
    if len(hull) < 3:
        raise ValueError("No solid foreground subject was found.")
    region = Image.new("L", alpha.size)
    ImageDraw.Draw(region).polygon(hull, fill=255)
    # Allow a soft edge outside the solid shape and keep keyed holes inside the hull.
    return ImageChops.multiply(alpha, region.filter(ImageFilter.MaxFilter(17)))


def _key_background(source: Image.Image) -> Image.Image:
    rgb = source.convert("RGB")
    width, height = rgb.size
    border = (
        (0, 0, width, 1),
        (0, height - 1, width, height),
        (0, 0, 1, height),
        (width - 1, 0, width, height),
    )
    border_histograms = [rgb.crop(box).histogram() for box in border]
    border_size = 2 * (width + height)
    key_red, key_green, key_blue = (
        _histogram_percentile(border_histograms, channel * 256, border_size / 2) for channel in range(3)
    )
    if min(key_red, key_blue) - key_green < 100:
        raise ValueError("The image border is not predominantly magenta.")
    difference = ImageChops.difference(rgb, Image.new("RGB", rgb.size, (key_red, key_green, key_blue)))
    red_distance, green_distance, blue_distance = difference.split()
    distance = ImageChops.lighter(ImageChops.lighter(red_distance, green_distance), blue_distance)
    border_noise = [distance.crop(box).histogram() for box in border]
    cutoff = max(12, _histogram_percentile(border_noise, 0, 0.98 * border_size) + 4)
    if cutoff > 45:
        raise ValueError("The magenta border is too uneven to remove.")
    alpha = distance.point([min(255, max(0, round((value - cutoff) * 255 / 64))) for value in range(256)])
    alpha = _limit_to_hull(alpha)

    # Suppress magenta spill near the silhouette, including the first fully opaque pixels.
    red, green, blue = rgb.split()
    spill = ImageChops.subtract(ImageChops.darker(red, blue), green)
    edge_weight = ImageOps.invert(alpha.filter(ImageFilter.MinFilter(11)))
    correction = ImageChops.multiply(spill, edge_weight).point([round(value / 2) for value in range(256)])
    rgba = Image.merge("RGBA", (
        ImageChops.subtract(red, correction),
        ImageChops.add(green, correction),
        ImageChops.subtract(blue, correction),
        alpha,
    ))
    return ImageOps.pad(rgba, _STAMP_SIZE, method=Image.Resampling.LANCZOS, color=(0, 0, 0, 0))
