"""Thread-safe plugin registry for WebCDP and MobileADB ``ChannelAdapter`` instances (Layer 3)."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from typing import Any

from nnos.channels.base import ChannelAdapter
from nnos.domain.enums import ChannelCode
from nnos.transports.base import Transport, TransportHealth, TransportKind


class ChannelRegistryError(RuntimeError):
    """Base error for channel adapter registration and lookup failures."""


class ChannelAlreadyRegisteredError(ChannelRegistryError):
    """Raised when registering a duplicate ``(channel_code, account_id)`` unless ``replace``."""


class ChannelNotRegisteredError(ChannelRegistryError, KeyError):
    """Raised when requesting an unregistered ``(channel_code, account_id)`` adapter."""


class ChannelRegistry:
    """Central plugin registry indexing ``ChannelAdapter`` slots by ``(channel, account_id)``."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._adapters: dict[tuple[ChannelCode, str], ChannelAdapter[Any]] = {}

    def register(
        self,
        adapter: ChannelAdapter[Any],
        *,
        replace: bool = False,
    ) -> ChannelAdapter[Any]:
        """Register a ``ChannelAdapter`` for its ``(channel_code, account_id)`` slot."""
        if not isinstance(adapter, ChannelAdapter):
            raise TypeError(
                f"Expected ChannelAdapter subclass instance, got {type(adapter).__name__}"
            )
        key = adapter.adapter_key
        with self._lock:
            if key in self._adapters and not replace:
                raise ChannelAlreadyRegisteredError(
                    f"Adapter already registered for {key[0].value}:{key[1]}"
                )
            self._adapters[key] = adapter
        return adapter

    def unregister(
        self,
        channel_code: ChannelCode,
        account_id: str = "default",
    ) -> ChannelAdapter[Any] | None:
        """Remove and return a registered adapter, or ``None`` if absent."""
        key = (channel_code, account_id.strip())
        with self._lock:
            return self._adapters.pop(key, None)

    def get(
        self,
        channel_code: ChannelCode,
        account_id: str = "default",
    ) -> ChannelAdapter[Any]:
        """Return the adapter for ``(channel_code, account_id)`` or raise if missing."""
        key = (channel_code, account_id.strip())
        with self._lock:
            adapter = self._adapters.get(key)
        if adapter is None:
            raise ChannelNotRegisteredError(
                f"No ChannelAdapter registered for {channel_code.value}:{account_id}"
            )
        return adapter

    def find(
        self,
        channel_code: ChannelCode,
        account_id: str = "default",
    ) -> ChannelAdapter[Any] | None:
        """Return the adapter for ``(channel_code, account_id)``, or ``None`` if absent."""
        key = (channel_code, account_id.strip())
        with self._lock:
            return self._adapters.get(key)

    def list_by_channel(self, channel_code: ChannelCode) -> tuple[ChannelAdapter[Any], ...]:
        """Return all registered account adapters for ``channel_code`` in registration order."""
        with self._lock:
            return tuple(
                adapter
                for (code, _account), adapter in self._adapters.items()
                if code == channel_code
            )

    def list_by_transport_kind(
        self,
        kind: TransportKind,
    ) -> tuple[ChannelAdapter[Any], ...]:
        """Return all registered adapters backed by ``kind`` (``WEB_CDP`` or ``MOBILE_ADB``)."""
        with self._lock:
            return tuple(
                adapter for adapter in self._adapters.values() if adapter.transport_kind == kind
            )

    def all_adapters(self) -> tuple[ChannelAdapter[Any], ...]:
        """Return every registered adapter in deterministic registration order."""
        with self._lock:
            return tuple(self._adapters.values())

    def transports(self) -> tuple[Transport, ...]:
        """Return deduplicated ``Transport`` instances across all registered adapters."""
        seen_ids: set[int] = set()
        unique: list[Transport] = []
        with self._lock:
            adapters = list(self._adapters.values())
        for adapter in adapters:
            transport_obj: Transport = adapter.transport
            obj_id = id(transport_obj)
            if obj_id not in seen_ids:
                seen_ids.add(obj_id)
                unique.append(transport_obj)
        return tuple(unique)

    def health_check_all(self) -> dict[tuple[ChannelCode, str], TransportHealth]:
        """Run ``health_check()`` on every registered adapter."""
        with self._lock:
            items = list(self._adapters.items())
        return {key: adapter.health_check() for key, adapter in items}

    def __contains__(self, key: tuple[ChannelCode, str] | ChannelCode) -> bool:
        with self._lock:
            if isinstance(key, ChannelCode):
                return any(code == key for code, _ in self._adapters)
            return (key[0], key[1].strip()) in self._adapters

    def __len__(self) -> int:
        with self._lock:
            return len(self._adapters)

    def __iter__(self) -> Iterator[ChannelAdapter[Any]]:
        return iter(self.all_adapters())
