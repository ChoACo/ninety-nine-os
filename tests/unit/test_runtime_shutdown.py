from __future__ import annotations

import pytest

from nnos.bootstrap import NnosRuntime


class _Worker:
    def shutdown(self, *, wait: bool) -> None:
        assert wait is True


class _Transport:
    def __init__(self, name: str, closed: list[str], *, fail: bool = False) -> None:
        self.transport_id = name
        self._closed = closed
        self._fail = fail

    def close(self) -> None:
        self._closed.append(self.transport_id)
        if self._fail:
            raise RuntimeError("close confirmation timed out")


class _Registry:
    def __init__(self, transports: tuple[_Transport, ...]) -> None:
        self._transports = transports

    def transports(self) -> tuple[_Transport, ...]:
        return self._transports


class _Database:
    def __init__(self, closed: list[str]) -> None:
        self._closed = closed

    def close(self) -> None:
        self._closed.append("database")


def _runtime(transports: tuple[_Transport, ...], closed: list[str]) -> NnosRuntime:
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.gpu_worker = _Worker()  # type: ignore[assignment]
    runtime.channel_registry = _Registry(transports)  # type: ignore[assignment]
    runtime.db = _Database(closed)  # type: ignore[assignment]
    return runtime


def test_shutdown_waits_for_every_registered_transport_before_closing_database() -> None:
    closed: list[str] = []
    transports = (
        _Transport("bunjang:default", closed),
        _Transport("band:default", closed),
    )
    runtime = _runtime(transports, closed)

    runtime.shutdown()

    assert closed == ["bunjang:default", "band:default", "database"]


def test_shutdown_attempts_all_transports_and_keeps_database_open_on_close_failure() -> None:
    closed: list[str] = []
    runtime = _runtime(
        (_Transport("bunjang:default", closed, fail=True), _Transport("fruits:default", closed)),
        closed,
    )

    with pytest.raises(RuntimeError, match="bunjang:default"):
        runtime.shutdown()

    assert closed == ["bunjang:default", "fruits:default"]
