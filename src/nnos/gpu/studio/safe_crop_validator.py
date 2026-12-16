"""Safe garment cutout crop validator (PR-196).

Ported from ninety-nine-seller-mvp's ``SafeCropValidator`` to prevent BiRefNet
cutout cropping from slicing garment collars/hems or committing blank/unmasked
alpha frames.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from PIL import Image


@dataclass(frozen=True)
class ValidatedCropBounds:
    left: int
    top: int
    right: int
    bottom: int
    foreground_fraction: float
    fallback_used: bool = False
    reason: str = "ok"

    @property
    def box(self) -> tuple[int, int, int, int]:
        return (self.left, self.top, self.right, self.bottom)

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)


class SafeCropValidator:
    """Validate alpha-mask cutout bounds with safe breathing padding and edge-cut guard."""

    def __init__(
        self,
        *,
        minimum_foreground_fraction: float = 0.04,
        maximum_foreground_fraction: float = 0.96,
        padding_fraction: float = 0.08,
        alpha_threshold: int = 16,
    ) -> None:
        if not (0.04 <= padding_fraction <= 0.15):
            raise ValueError("padding_fraction must be between 0.04 and 0.15")
        self.minimum_foreground_fraction = float(minimum_foreground_fraction)
        self.maximum_foreground_fraction = float(maximum_foreground_fraction)
        self.padding_fraction = float(padding_fraction)
        self.alpha_threshold = int(alpha_threshold)

    def validate_rgba(self, rgba: Image.Image) -> ValidatedCropBounds:
        """Compute validated padded crop bounds for an RGBA garment cutout.

        Raises ``ValueError`` if the alpha mask is completely empty. If the
        foreground fraction is out of bounds or the crop perimeter hits a sharp
        garment-edge cut risk, gracefully falls back to the full unclipped frame.
        """
        img = rgba if rgba.mode == "RGBA" else rgba.convert("RGBA")
        width, height = img.size
        if width <= 0 or height <= 0:
            raise ValueError("Cutout image has invalid dimensions")

        alpha = img.getchannel("A")
        binary = alpha.point(lambda v: 255 if v >= self.alpha_threshold else 0)
        bbox = binary.getbbox()
        if bbox is None:
            raise ValueError("Cutout has an empty alpha mask")

        hist = binary.histogram()
        fg_pixels = hist[255] if len(hist) > 255 else 0
        total_pixels = max(1, width * height)
        fg_fraction = fg_pixels / total_pixels

        if fg_fraction < self.minimum_foreground_fraction:
            return ValidatedCropBounds(
                left=0,
                top=0,
                right=width,
                bottom=height,
                foreground_fraction=fg_fraction,
                fallback_used=True,
                reason="foreground_too_small",
            )
        if fg_fraction > self.maximum_foreground_fraction:
            return ValidatedCropBounds(
                left=0,
                top=0,
                right=width,
                bottom=height,
                foreground_fraction=fg_fraction,
                fallback_used=True,
                reason="foreground_too_large",
            )

        s_left, s_top, s_right, s_bottom = bbox
        s_w = s_right - s_left
        s_h = s_bottom - s_top
        pad_x = max(2, round(s_w * self.padding_fraction))
        pad_y = max(2, round(s_h * self.padding_fraction))

        left = max(0, s_left - pad_x)
        top = max(0, s_top - pad_y)
        right = min(width, s_right + pad_x)
        bottom = min(height, s_bottom + pad_y)

        if self._has_cut_edge_risk(img, left, top, right, bottom):
            return ValidatedCropBounds(
                left=0,
                top=0,
                right=width,
                bottom=height,
                foreground_fraction=fg_fraction,
                fallback_used=True,
                reason="cut_edge_risk",
            )

        return ValidatedCropBounds(
            left=left,
            top=top,
            right=right,
            bottom=bottom,
            foreground_fraction=fg_fraction,
            fallback_used=False,
            reason="ok",
        )

    @staticmethod
    def _has_cut_edge_risk(
        image: Image.Image,
        left: int,
        top: int,
        right: int,
        bottom: int,
    ) -> bool:
        width, height = image.size
        px = image.load()
        if px is None:
            return False
        strong_edges = 0
        samples = 0

        def _compare(x1: int, y1: int, x2: int, y2: int) -> None:
            nonlocal strong_edges, samples
            if not (0 <= x1 < width and 0 <= x2 < width and 0 <= y1 < height and 0 <= y2 < height):
                return
            samples += 1
            p1 = px[x1, y1]
            p2 = px[x2, y2]
            # Check both RGB contrast and alpha cliff across the proposed crop seam
            if p1[3] >= 32 and p2[3] >= 32:
                delta = abs(p1[0] - p2[0]) + abs(p1[1] - p2[1]) + abs(p1[2] - p2[2])
                if delta > 150:
                    strong_edges += 1
            elif abs(p1[3] - p2[3]) > 150:
                strong_edges += 1

        step = max(1, min(right - left, bottom - top) // 160)
        for x in range(left, right, step):
            if top > 0:
                _compare(x, top, x, top - 1)
            if bottom < height:
                _compare(x, bottom - 1, x, bottom)
        for y in range(top, bottom, step):
            if left > 0:
                _compare(left, y, left - 1, y)
            if right < width:
                _compare(right - 1, y, right, y)

        return samples > 0 and strong_edges > max(3, math.ceil(samples * 0.03))


__all__ = [
    "SafeCropValidator",
    "ValidatedCropBounds",
]
