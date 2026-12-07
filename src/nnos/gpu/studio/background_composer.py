"""Local editorial background and shadow composition for BiRefNet cutouts."""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

CANVAS_SIZE = (1_200, 1_200)
JPEG_QUALITY = 90


class StudioBackground(StrEnum):
    """Built-in editorial studio backgrounds and automatic selection."""

    AUTO = "AUTO"
    EDITORIAL_OFFWHITE = "EDITORIAL_OFFWHITE"
    SOFT_COOL_GRAY = "SOFT_COOL_GRAY"
    WARM_STONE = "WARM_STONE"
    PURE_WHITE = "PURE_WHITE"


_COLORS: dict[StudioBackground, tuple[int, int, int]] = {
    StudioBackground.EDITORIAL_OFFWHITE: (245, 245, 243),
    StudioBackground.SOFT_COOL_GRAY: (233, 236, 239),
    StudioBackground.WARM_STONE: (239, 236, 230),
    StudioBackground.PURE_WHITE: (255, 255, 255),
}


def garment_mean_luminance(rgba: Image.Image) -> float:
    """Return alpha-weighted Rec.709 luminance for the visible garment pixels."""
    image = rgba.convert("RGBA")
    rgb = image.convert("RGB")
    alpha = image.getchannel("A")
    total_alpha = sum(value * count for value, count in enumerate(alpha.histogram()))
    if total_alpha == 0:
        raise ValueError("Cutout has an empty alpha mask")
    alpha_mean = total_alpha / (alpha.width * alpha.height)
    masked = Image.new("RGB", rgb.size, (0, 0, 0))
    masked.paste(rgb, mask=alpha)
    channels = [
        sum(value * count for value, count in enumerate(channel.histogram()))
        / (alpha.width * alpha.height)
        * 255
        / alpha_mean
        for channel in masked.split()
    ]
    red, green, blue = channels
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def select_background(
    rgba: Image.Image,
    *,
    requested: str | StudioBackground = StudioBackground.AUTO,
    market_tier: str = "",
    base_list_price_krw: int = 0,
) -> StudioBackground | str:
    """Resolve AUTO by product tier/price first, then visible clothing brightness."""
    raw = requested.value if isinstance(requested, StudioBackground) else str(requested)
    normalized = raw.strip().upper()
    if normalized != StudioBackground.AUTO.value:
        try:
            return StudioBackground(normalized)
        except ValueError:
            # A filename selects a user-provided image in the configured backgrounds folder.
            if Path(raw).name != raw or not raw.strip():
                raise ValueError(f"Unknown studio background preset: {raw!r}") from None
            return raw
    if market_tier.strip().upper() == "HIGH_END" or base_list_price_krw >= 100_000:
        return StudioBackground.WARM_STONE
    if garment_mean_luminance(rgba) >= 205:
        return StudioBackground.SOFT_COOL_GRAY
    return StudioBackground.EDITORIAL_OFFWHITE


def _background(
    size: tuple[int, int],
    preset: StudioBackground | str,
    backgrounds_dir: Path | None,
) -> Image.Image:
    if isinstance(preset, str) and preset not in StudioBackground._value2member_map_:
        if backgrounds_dir is None:
            raise ValueError("Custom backgrounds require a studio_backgrounds directory")
        custom_path = (backgrounds_dir / preset).resolve(strict=False)
        if custom_path.parent != backgrounds_dir.resolve(strict=False) or not custom_path.is_file():
            raise ValueError(f"Custom studio background not found: {preset}")
        with Image.open(custom_path) as opened:
            return ImageOps.fit(opened.convert("RGB"), size, method=Image.Resampling.LANCZOS)
    selected = StudioBackground(preset)
    color = _COLORS[selected]
    background = Image.new("RGB", size, color)
    if selected in {StudioBackground.EDITORIAL_OFFWHITE, StudioBackground.WARM_STONE}:
        # Deterministic, very low-amplitude paper/plaster grain; entirely local Pillow CPU work.
        noise_level = 2.2 if selected == StudioBackground.EDITORIAL_OFFWHITE else 1.3
        noise = Image.effect_noise(size, noise_level)
        noise = noise.point(lambda value: 124 + (value - 128) // 5)
        overlay = Image.merge("RGB", (noise, noise, noise))
        background = Image.blend(background, overlay, 0.035)
    if selected == StudioBackground.WARM_STONE:
        radial = Image.new("L", size, 0)
        draw = ImageDraw.Draw(radial)
        draw.ellipse((120, 70, size[0] - 120, size[1] - 170), fill=76)
        radial = radial.filter(ImageFilter.GaussianBlur(210))
        light = Image.new("RGB", size, (255, 253, 248))
        background = Image.composite(light, background, radial)
    return background


def _fit_cutout(rgba: Image.Image, size: tuple[int, int]) -> tuple[Image.Image, tuple[int, int]]:
    alpha = rgba.getchannel("A")
    bounds = alpha.getbbox()
    if bounds is None:
        raise ValueError("Cutout has an empty alpha mask")
    cutout = rgba.crop(bounds)
    # 84% of the square canvas, preserving garment proportions and centering.
    edge = min(size) * 0.84
    scale = min(edge / cutout.width, edge / cutout.height)
    dimensions = (max(1, round(cutout.width * scale)), max(1, round(cutout.height * scale)))
    cutout = cutout.resize(dimensions, Image.Resampling.LANCZOS)
    # Soften only the alpha contour by one pixel to avoid hard segmentation edges.
    softened = cutout.getchannel("A").filter(ImageFilter.GaussianBlur(0.55))
    cutout.putalpha(softened)
    return cutout, ((size[0] - dimensions[0]) // 2, (size[1] - dimensions[1]) // 2)


def _shadow_layer(
    size: tuple[int, int], alpha: Image.Image, position: tuple[int, int],
    *, blur: float, offset: tuple[int, int], opacity: int,
) -> Image.Image:
    mask = Image.new("L", size, 0)
    mask.paste(alpha, (position[0] + offset[0], position[1] + offset[1]))
    mask = mask.filter(ImageFilter.GaussianBlur(blur)).point(lambda value: value * opacity // 255)
    layer = Image.new("RGBA", size, (36, 36, 38, 0))
    layer.putalpha(mask)
    return layer


def _watermark(image: Image.Image) -> Image.Image:
    overlay = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font: Any
    small: Any
    try:
        font = ImageFont.truetype("arial.ttf", 35)
        small = ImageFont.truetype("arial.ttf", 10)
    except OSError:
        font, small = ImageFont.load_default(), ImageFont.load_default()
    color = (60, 60, 60, 89)
    draw.text((1_095, 1_105), "99", font=font, fill=color, anchor="mm")
    draw.text((1_095, 1_137), "NINETY-NINE", font=small, fill=color, anchor="mm")
    return Image.alpha_composite(image.convert("RGBA"), overlay)


class EditorialBackgroundComposer:
    """Pure local alpha-mask compositor producing 1200px Q90 JPEG images."""

    def __init__(self, backgrounds_dir: str | Path | None = None) -> None:
        self.backgrounds_dir = Path(backgrounds_dir) if backgrounds_dir is not None else None

    def compose(
        self,
        rgba: Image.Image,
        *,
        requested: str | StudioBackground = StudioBackground.AUTO,
        market_tier: str = "",
        base_list_price_krw: int = 0,
        watermark: bool = True,
        natural_shadow: bool = True,
        output_path: str | Path | None = None,
        size: tuple[int, int] = CANVAS_SIZE,
    ) -> Image.Image:
        cutout = rgba.convert("RGBA")
        selected = select_background(
            cutout,
            requested=requested,
            market_tier=market_tier,
            base_list_price_krw=base_list_price_krw,
        )
        garment, position = _fit_cutout(cutout, size)
        background = _background(size, selected, self.backgrounds_dir).convert("RGBA")
        alpha = garment.getchannel("A")
        # Tight contact shadow + larger, lower/right diffused shadow.
        if natural_shadow:
            background = Image.alpha_composite(
                background,
                _shadow_layer(size, alpha, position, blur=5, offset=(2, 5), opacity=75),
            )
            background = Image.alpha_composite(
                background,
                _shadow_layer(size, alpha, position, blur=24, offset=(8, 25), opacity=48),
            )
        background.alpha_composite(garment, position)
        result = _watermark(background) if watermark else background
        result = result.convert("RGB")
        if output_path is not None:
            destination = Path(output_path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            result.save(destination, format="JPEG", quality=JPEG_QUALITY, optimize=True)
        return result


__all__ = [
    "CANVAS_SIZE", "JPEG_QUALITY", "EditorialBackgroundComposer", "StudioBackground",
    "garment_mean_luminance", "select_background",
]
