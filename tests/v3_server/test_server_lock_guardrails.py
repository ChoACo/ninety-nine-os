"""Server Freeze Lock Guardrails: prevent accidental deletion, shrinkage, or rule drift."""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MANIFEST_PATH = REPO_ROOT / "PROTECTED_SERVER_MANIFEST.json"


def test_protected_server_manifest_files_intact_and_not_shrunk() -> None:
    assert MANIFEST_PATH.is_file(), "PROTECTED_SERVER_MANIFEST.json is missing!"
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    protected = manifest.get("protected_files") or {}
    assert len(protected) >= 18

    for rel_path, spec in protected.items():
        target = REPO_ROOT / rel_path
        assert target.is_file(), f"Protected server file deleted or moved: {rel_path}"
        text = target.read_text(encoding="utf-8")
        line_count = len(text.splitlines())
        min_lines = int(spec["min_lines"])
        assert line_count >= min_lines, (
            f"Protected file shrunk below safety floor ({line_count} < {min_lines}): {rel_path}. "
            "Unauthorized simplification/truncation is blocked."
        )
        for sym in spec.get("required_symbols") or ():
            assert sym in text, (
                f"Required invariant symbol {sym!r} missing from protected file: {rel_path}"
            )


def test_server_freeze_hooks_and_ai_rule_exist() -> None:
    assert (REPO_ROOT / ".githooks" / "pre-commit").is_file()
    assert (REPO_ROOT / ".githooks" / "pre-push").is_file()
    assert (REPO_ROOT / ".agent" / "rules" / "server-freeze-lock.md").is_file()
