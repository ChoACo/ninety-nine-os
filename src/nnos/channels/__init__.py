"""Marketplace channel adapter contracts and plugin registry (Layer 3)."""

from __future__ import annotations

from nnos.channels.base import (
    ChannelAdapter,
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.channels.registry import (
    ChannelAlreadyRegisteredError,
    ChannelNotRegisteredError,
    ChannelRegistry,
    ChannelRegistryError,
)

__all__ = [
    "ChannelAdapter",
    "ChannelAlreadyRegisteredError",
    "ChannelNotRegisteredError",
    "ChannelRegistry",
    "ChannelRegistryError",
    "MutationOutcome",
    "PublishOutcome",
    "PublishRequest",
    "SoldSignal",
]
