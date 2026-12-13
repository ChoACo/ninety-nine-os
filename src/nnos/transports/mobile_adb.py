"""Mobile ADB transport extension slot for Tier-2 marketplaces (Karrot, Charan, Joongna).

Abstracts all Android Debug Bridge interactions behind an injectable ``AdbRunner`` protocol
so unit and contract tests run deterministically without ``adb.exe`` or an Android emulator.
"""

from __future__ import annotations

import json
import os
import posixpath
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from nnos.config.paths import default_app_root
from nnos.domain.entities import kst_now_iso
from nnos.transports.base import (
    GLOBAL_SESSION_MUTEX_COORDINATOR,
    ForensicBundle,
    SessionLease,
    SessionMutexCoordinator,
    TransportConnectionError,
    TransportError,
    TransportHealth,
    TransportKind,
    sanitize_forensic_label,
)

KARROT_PACKAGE = "com.towneers.www"
CHARAN_PACKAGE = "live.charan.app"
JOONGNA_PACKAGE = "com.quisquic.joongna"


@dataclass(frozen=True, slots=True)
class AdbCommandResult:
    """Immutable output of a single ADB command invocation."""

    args: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str = ""

    @property
    def ok(self) -> bool:
        """Return ``True`` when the command exited with status 0."""
        return self.returncode == 0


@runtime_checkable
class AdbRunner(Protocol):
    """Injectable ADB command executor allowing zero-ADB deterministic testing."""

    def run(self, args: Sequence[str], *, timeout_sec: float = 15.0) -> AdbCommandResult:
        """Execute ``adb <args>`` and return ``AdbCommandResult``."""
        ...


class SubprocessAdbRunner:
    """Production ``adb`` subprocess runner with safe missing-binary handling."""

    def __init__(
        self,
        adb_path: str | Path | None = None,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._explicit_adb = str(adb_path).strip() if adb_path is not None else ""
        self._environ = environ

    def resolve_adb_executable(self) -> str:
        if self._explicit_adb:
            return self._explicit_adb
        env = os.environ if self._environ is None else self._environ
        env_adb = env.get("NNOS_ADB_PATH", "").strip()
        if env_adb:
            return env_adb
        discovered = shutil.which("adb")
        return discovered if discovered is not None else "adb"

    def run(self, args: Sequence[str], *, timeout_sec: float = 15.0) -> AdbCommandResult:
        executable = self.resolve_adb_executable()
        cmd = [executable, *(str(a) for a in args)]
        try:
            run_kwargs: dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": timeout_sec,
                "check": False,
            }
            if os.name == "nt":
                run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            completed = subprocess.run(cmd, **run_kwargs)
            return AdbCommandResult(
                args=tuple(str(a) for a in args),
                returncode=int(completed.returncode),
                stdout=completed.stdout,
                stderr=completed.stderr,
            )
        except FileNotFoundError:
            return AdbCommandResult(
                args=tuple(str(a) for a in args),
                returncode=127,
                stdout="",
                stderr=f"adb executable not found: {executable!r}",
            )
        except subprocess.TimeoutExpired:
            return AdbCommandResult(
                args=tuple(str(a) for a in args),
                returncode=124,
                stdout="",
                stderr=f"adb command timed out after {timeout_sec}s",
            )


class MobileADBTransport:
    """Sleep-resilient ADB transport for Android-only secondhand marketplaces."""

    def __init__(
        self,
        *,
        device_serial: str,
        app_package: str,
        app_activity: str | None = None,
        remote_gallery_dir: str = "/sdcard/Pictures/NinetyNineOS",
        forensics_root: str | Path | None = None,
        adb_runner: AdbRunner | None = None,
        mutex_coordinator: SessionMutexCoordinator = GLOBAL_SESSION_MUTEX_COORDINATOR,
    ) -> None:
        cleaned_serial = device_serial.strip()
        cleaned_package = app_package.strip()
        if not cleaned_serial:
            raise ValueError("device_serial must be non-empty")
        if not cleaned_package:
            raise ValueError("app_package must be non-empty")

        self._device_serial = cleaned_serial
        self._app_package = cleaned_package
        self._app_activity = app_activity.strip() if app_activity and app_activity.strip() else None
        self._remote_gallery_dir = posixpath.normpath(remote_gallery_dir.strip() or "/sdcard/DCIM")
        self._forensics_root = (
            Path(forensics_root).expanduser().resolve(strict=False)
            if forensics_root is not None
            else (default_app_root() / "forensics").resolve(strict=False)
        )
        self._runner: AdbRunner = adb_runner if adb_runner is not None else SubprocessAdbRunner()
        self._mutex_coordinator = mutex_coordinator

    @property
    def kind(self) -> TransportKind:
        return TransportKind.MOBILE_ADB

    @property
    def device_serial(self) -> str:
        return self._device_serial

    @property
    def app_package(self) -> str:
        return self._app_package

    @property
    def app_activity(self) -> str | None:
        return self._app_activity

    @property
    def remote_gallery_dir(self) -> str:
        return self._remote_gallery_dir

    @property
    def transport_id(self) -> str:
        return f"mobile_adb:{self._device_serial}:{self._app_package}"

    @property
    def resource_key(self) -> str:
        """Per-device mutex key preventing two mobile apps from colliding on one Android device."""
        return f"mobile_adb_device:{self._device_serial}"

    def _adb(self, *subargs: str, timeout_sec: float = 15.0) -> AdbCommandResult:
        return self._runner.run(("-s", self._device_serial, *subargs), timeout_sec=timeout_sec)

    def acquire_session(
        self,
        purpose: str = "session",
        *,
        timeout_sec: float | None = None,
        blocking: bool = True,
    ) -> AbstractContextManager[SessionLease]:
        """Acquire exclusive per-device session mutex."""
        return self._mutex_coordinator.acquire(
            transport_id=self.transport_id,
            resource_key=self.resource_key,
            kind=self.kind,
            purpose=purpose,
            timeout_sec=timeout_sec,
            blocking=blocking,
        )

    def check_transport(self) -> TransportHealth:
        """Verify ADB device online state and target marketplace package installation."""
        state_res = self._adb("get-state")
        device_state = state_res.stdout.strip().lower()
        if not state_res.ok or device_state != "device":
            detail = state_res.stderr.strip() or f"ADB device state={device_state or 'offline'}"
            return TransportHealth(
                kind=TransportKind.MOBILE_ADB,
                transport_id=self.transport_id,
                connected=False,
                target_ready=False,
                endpoint=self._device_serial,
                detail=detail,
                metadata={
                    "device_serial": self._device_serial,
                    "app_package": self._app_package,
                },
            )

        pkg_res = self._adb("shell", "pm", "path", self._app_package)
        package_installed = pkg_res.ok and "package:" in pkg_res.stdout
        return TransportHealth(
            kind=TransportKind.MOBILE_ADB,
            transport_id=self.transport_id,
            connected=True,
            target_ready=package_installed,
            endpoint=self._device_serial,
            detail=(
                f"Device online and {self._app_package} installed"
                if package_installed
                else f"Device online but package {self._app_package} not found"
            ),
            metadata={
                "device_serial": self._device_serial,
                "app_package": self._app_package,
            },
        )

    def stage_media_to_gallery(
        self,
        local_paths: Sequence[str | Path],
        *,
        remote_subdir: str | None = None,
    ) -> tuple[str, ...]:
        """Push local images onto Android storage and trigger ``MEDIA_SCANNER_SCAN_FILE``."""
        if not local_paths:
            return ()

        resolved_files: list[Path] = []
        for raw in local_paths:
            candidate = Path(raw).expanduser().resolve(strict=False)
            if not candidate.is_file():
                raise FileNotFoundError(f"Media file does not exist: {candidate}")
            resolved_files.append(candidate)

        target_dir = (
            posixpath.join(self._remote_gallery_dir, remote_subdir.strip("/"))
            if remote_subdir and remote_subdir.strip("/")
            else self._remote_gallery_dir
        )

        mkdir_res = self._adb("shell", "mkdir", "-p", target_dir)
        if not mkdir_res.ok:
            raise TransportError(
                f"Failed to create Android gallery directory {target_dir!r}: {mkdir_res.stderr}"
            )

        staged_remote_paths: list[str] = []
        for index, local_file in enumerate(resolved_files):
            remote_name = f"{index:02d}_{local_file.name}"
            remote_path = posixpath.join(target_dir, remote_name)
            push_res = self._adb("push", str(local_file), remote_path, timeout_sec=30.0)
            if not push_res.ok:
                raise TransportError(
                    f"ADB push failed for {local_file} -> {remote_path}: {push_res.stderr}"
                )
            scan_res = self._adb(
                "shell",
                "am",
                "broadcast",
                "-a",
                "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                "-d",
                f"file://{remote_path}",
            )
            if not scan_res.ok:
                raise TransportError(
                    f"Android MediaScanner broadcast failed for {remote_path}: {scan_res.stderr}"
                )
            staged_remote_paths.append(remote_path)

        return tuple(staged_remote_paths)

    def dump_ui_hierarchy(
        self,
        *,
        remote_dump_path: str = "/sdcard/nnos_window_dump.xml",
    ) -> str:
        """Capture and return the current Android UIAutomator XML hierarchy."""
        dump_res = self._adb("shell", "uiautomator", "dump", remote_dump_path)
        if not dump_res.ok:
            raise TransportError(
                f"uiautomator dump failed on {self._device_serial}: {dump_res.stderr}"
            )
        cat_res = self._adb("exec-out", "cat", remote_dump_path)
        xml_text = cat_res.stdout.strip()
        if not cat_res.ok or "<hierarchy" not in xml_text:
            raise TransportError(
                f"Invalid UI hierarchy XML read from {remote_dump_path}: {cat_res.stderr}"
            )
        return xml_text

    def ensure_foreground_app(self) -> bool:
        """Ensure ``app_package`` is in the foreground, launching it if needed."""
        focus_res = self._adb("shell", "dumpsys", "window", "displays")
        if focus_res.ok and self._app_package in focus_res.stdout:
            return True

        if self._app_activity is not None:
            component = f"{self._app_package}/{self._app_activity}"
            launch_res = self._adb("shell", "am", "start", "-n", component)
        else:
            launch_res = self._adb(
                "shell",
                "monkey",
                "-p",
                self._app_package,
                "-c",
                "android.intent.category.LAUNCHER",
                "1",
            )

        if not launch_res.ok:
            raise TransportConnectionError(
                f"Failed to bring {self._app_package} to foreground on {self._device_serial}: "
                f"{launch_res.stderr}"
            )
        return True

    def heal_after_sleep(self) -> TransportHealth:
        """Reconnect ADB transport after host sleep (TCP emulator/device or USB reconnect)."""
        if ":" in self._device_serial:
            _ = self._runner.run(("connect", self._device_serial), timeout_sec=10.0)
        else:
            _ = self._adb("reconnect", "offline", timeout_sec=10.0)
        health = self.check_transport()
        return TransportHealth(
            kind=health.kind,
            transport_id=health.transport_id,
            connected=health.connected,
            target_ready=health.target_ready,
            endpoint=health.endpoint,
            detail=f"ADB post-sleep check: {health.detail}",
            checked_at=health.checked_at,
            metadata={**health.metadata, "heal_action": "adb_reconnect"},
        )

    def capture_forensics(self, label: str) -> ForensicBundle:
        """Capture UIAutomator XML hierarchy and device diagnostics into a forensic bundle."""
        captured_at = kst_now_iso()
        safe_label = sanitize_forensic_label(label)
        ts_slug = captured_at.replace(":", "").replace("+", "_")
        serial_slug = sanitize_forensic_label(self._device_serial)
        bundle_dir = (
            self._forensics_root
            / f"adb_{serial_slug}_{self._app_package}"
            / f"{ts_slug}_{safe_label}"
        )
        bundle_dir.mkdir(parents=True, exist_ok=True)

        artifacts: dict[str, Path] = {}
        capture_errors: list[str] = []

        try:
            xml_text = self.dump_ui_hierarchy()
            xml_path = bundle_dir / "ui_hierarchy.xml"
            xml_path.write_text(xml_text, encoding="utf-8")
            artifacts["ui_hierarchy"] = xml_path
        except Exception as exc:
            capture_errors.append(str(exc))

        meta_payload: dict[str, Any] = {
            "transport_id": self.transport_id,
            "kind": self.kind.value,
            "device_serial": self._device_serial,
            "app_package": self._app_package,
            "label": label,
            "captured_at": captured_at,
            "capture_errors": capture_errors,
        }
        meta_path = bundle_dir / "metadata.json"
        meta_path.write_text(
            json.dumps(meta_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        artifacts["metadata"] = meta_path

        return ForensicBundle(
            transport_id=self.transport_id,
            kind=TransportKind.MOBILE_ADB,
            label=label,
            bundle_dir=bundle_dir,
            captured_at=captured_at,
            artifacts=artifacts,
            metadata=meta_payload,
        )

    def close(self) -> None:
        """Disconnect TCP ADB endpoint if applicable; USB devices remain attached."""
        if ":" in self._device_serial:
            _ = self._runner.run(("disconnect", self._device_serial), timeout_sec=5.0)
