"""FruitsFamily marketplace adapter and form mapping."""

from __future__ import annotations

from nnos.channels.fruits.adapter import FruitsAdapter, FruitsPageProtocol
from nnos.channels.fruits.mapper import FRUITS_COLORS, fruits_product_spec, map_sku_to_fruits
from nnos.channels.fruits.selectors import DEFAULT_FRUITS_URL

__all__ = [
    "DEFAULT_FRUITS_URL",
    "FRUITS_COLORS",
    "FruitsAdapter",
    "FruitsPageProtocol",
    "fruits_product_spec",
    "map_sku_to_fruits",
]
