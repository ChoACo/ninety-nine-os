from __future__ import annotations

from pathlib import Path

from PIL import Image

from nnos.gpu.studio.background_composer import (
    EditorialBackgroundComposer,
    StudioBackground,
    garment_mean_luminance,
    select_background,
)


def _garment(color: tuple[int, int, int]) -> Image.Image:
    image = Image.new("RGBA", (180, 240), (0, 0, 0, 0))
    for x in range(40, 140):
        for y in range(20, 220):
            image.putpixel((x, y), (*color, 255))
    return image


def test_auto_background_uses_luminance_tier_and_price() -> None:
    dark = _garment((35, 40, 45))
    bright = _garment((235, 235, 235))
    assert garment_mean_luminance(dark) < 205
    assert select_background(dark) == StudioBackground.EDITORIAL_OFFWHITE
    assert select_background(bright) == StudioBackground.SOFT_COOL_GRAY
    assert select_background(dark, market_tier="HIGH_END") == StudioBackground.WARM_STONE
    assert select_background(dark, base_list_price_krw=100_000) == StudioBackground.WARM_STONE


def test_composer_centers_cutout_at_84_percent_and_toggles_watermark(tmp_path: Path) -> None:
    garment = _garment((38, 45, 52))
    composer = EditorialBackgroundComposer(tmp_path / "studio_backgrounds")
    with_mark = composer.compose(garment, watermark=True)
    without_mark = composer.compose(garment, watermark=False)
    assert with_mark.size == (1_200, 1_200)
    assert with_mark.getbbox() == without_mark.getbbox()
    assert with_mark.crop((1_030, 1_075, 1_180, 1_175)).tobytes() != without_mark.crop(
        (1_030, 1_075, 1_180, 1_175)
    ).tobytes()
    garment_pixels = Image.eval(without_mark.convert("L"), lambda value: 255 if value < 100 else 0)
    bounds = garment_pixels.getbbox()
    assert bounds is not None
    assert bounds[2] - bounds[0] == 504  # 100px source garment / 200px source crop * 84%


def test_custom_background_is_loaded_from_configured_folder(tmp_path: Path) -> None:
    backgrounds = tmp_path / "studio_backgrounds"
    backgrounds.mkdir()
    Image.new("RGB", (2, 2), "#bbaacc").save(backgrounds / "custom.png")
    output = tmp_path / "result.jpg"
    result = EditorialBackgroundComposer(backgrounds).compose(
        _garment((35, 40, 45)), requested="custom.png", watermark=False, output_path=output
    )
    assert output.is_file()
    assert result.size == (1_200, 1_200)
