"""Windows DPAPI-backed secret storage (Layer 1)."""

from __future__ import annotations

import base64
import ctypes
import json
import os
import tempfile
from collections.abc import Mapping
from ctypes import wintypes
from pathlib import Path
from threading import RLock
from typing import Any

from nnos.config.paths import StorageConfig, default_app_root

_DEFAULT_SERVICE = "NinetyNineOS"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
# Only shared API credentials may be resolved from the fallback store. Shop
# preferences such as ``studio_watermark`` must never leak between profiles.
_SHARED_FALLBACK_SUFFIXES = ("_api_key",)


class SecureStoreError(RuntimeError):
    """Raised when the DPAPI store cannot be read, decrypted, or written."""


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_byte)),
    ]


def _blob(value: bytes) -> tuple[_DataBlob, ctypes.Array[ctypes.c_char]]:
    buffer = ctypes.create_string_buffer(value)
    return (
        _DataBlob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))),
        buffer,
    )


def _crypt_protect(value: bytes, *, entropy: bytes) -> bytes:
    if os.name != "nt":
        raise SecureStoreError("보안 저장소는 Windows DPAPI 환경에서만 사용할 수 있습니다.")
    input_blob, input_buffer = _blob(value)
    entropy_blob, entropy_buffer = _blob(entropy)
    output_blob = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    success = crypt32.CryptProtectData(
        ctypes.byref(input_blob),
        "Ninety-Nine OS secret",
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    _ = input_buffer, entropy_buffer
    if not success:
        raise SecureStoreError("Windows DPAPI 암호화에 실패했습니다.")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        kernel32.LocalFree(output_blob.pbData)


def _crypt_unprotect(value: bytes, *, entropy: bytes) -> bytes:
    if os.name != "nt":
        raise SecureStoreError("보안 저장소는 Windows DPAPI 환경에서만 사용할 수 있습니다.")
    input_blob, input_buffer = _blob(value)
    entropy_blob, entropy_buffer = _blob(entropy)
    output_blob = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    success = crypt32.CryptUnprotectData(
        ctypes.byref(input_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        _CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(output_blob),
    )
    _ = input_buffer, entropy_buffer
    if not success:
        raise SecureStoreError("Windows DPAPI 복호화에 실패했습니다.")
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        kernel32.LocalFree(output_blob.pbData)


def default_secure_store_path(
    storage: StorageConfig | None = None,
    *,
    app_root: str | Path | None = None,
) -> Path:
    """Resolve the secret file under the configured application root."""

    if app_root is not None:
        root = Path(app_root).expanduser().resolve(strict=False)
    elif storage is not None:
        root = storage.app_root
    else:
        root = default_app_root()
    return (root / "security" / "secrets.json").resolve(strict=False)


class SecureStore:
    """Small DPAPI-backed key/value store bound to the current Windows user."""

    _process_lock = RLock()

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        service: str = _DEFAULT_SERVICE,
        fallback_path: str | Path | None = None,
    ) -> None:
        self.path = (
            Path(path).expanduser().resolve(strict=False)
            if path is not None
            else default_secure_store_path()
        )
        self._service = service
        self._entropy = f"{service}:v1".encode()
        fallback = (
            Path(fallback_path).expanduser().resolve(strict=False)
            if fallback_path is not None
            else None
        )
        # The fallback store is read-only: writes always stay in ``self.path``.
        # Guard against a profile that points at the master file itself.
        self._fallback = (
            SecureStore(fallback, service=service)
            if fallback is not None and fallback != self.path
            else None
        )
        # UI, settings, and channel clients may own separate instances of the
        # same file, so the lock is process-wide rather than per-instance.
        self._lock = self._process_lock

    def _read(self, *, strict: bool = False) -> dict[str, str]:
        if not self.path.is_file():
            return {}
        try:
            payload: Any = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            if strict:
                raise SecureStoreError("손상된 보안 저장소를 덮어쓰지 않았습니다.") from exc
            return {}
        if not isinstance(payload, Mapping) or payload.get("version") != 1:
            if strict:
                raise SecureStoreError("지원하지 않는 보안 저장소를 덮어쓰지 않았습니다.")
            return {}
        values = payload.get("values")
        if not isinstance(values, Mapping) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in values.items()
        ):
            if strict:
                raise SecureStoreError("손상된 보안 저장소 항목을 덮어쓰지 않았습니다.")
            return {}
        return {
            key: value
            for key, value in values.items()
            if isinstance(key, str) and isinstance(value, str)
        }

    def _write(self, values: Mapping[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        payload = {"version": 1, "values": dict(values)}
        with temporary.open("w", encoding="utf-8", newline="") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, self.path)

    def set(self, name: str, value: str) -> None:
        key = str(name).strip()
        if not key:
            raise ValueError("보안 저장소 키 이름이 비어 있습니다.")
        with self._lock:
            values = self._read(strict=True)
            if value:
                protected = _crypt_protect(value.encode("utf-8"), entropy=self._entropy)
                values[key] = base64.b64encode(protected).decode("ascii")
            else:
                values.pop(key, None)
            self._write(values)

    def get(self, name: str) -> str:
        key = str(name).strip()
        with self._lock:
            encoded = self._read().get(key, "")
        if not encoded and self._fallback is not None and key.casefold().endswith(
            _SHARED_FALLBACK_SUFFIXES
        ):
            return self._fallback.get(key)
        if not encoded:
            return ""
        try:
            protected = base64.b64decode(encoded, validate=True)
            return _crypt_unprotect(protected, entropy=self._entropy).decode("utf-8")
        except (ValueError, UnicodeError, SecureStoreError):
            return ""

    def delete(self, name: str) -> None:
        self.set(name, "")


def temporary_secure_store_path(prefix: str = "nnos-secure-") -> Path:
    """Return a test-only location without creating a plaintext secret file."""

    return Path(tempfile.gettempdir()) / f"{prefix}{os.getpid()}.json"


__all__ = [
    "SecureStore",
    "SecureStoreError",
    "default_secure_store_path",
    "temporary_secure_store_path",
]
