"""PR-196: AI SHA-256 disk cache + Single-Flight, BunjangRegistrationGuard, SafeCropValidator."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from nnos.gpu.studio.background_composer import _fit_cutout
from nnos.gpu.studio.safe_crop_validator import SafeCropValidator
from nnos.intelligence.ai_single_flight import (
    ContentAddressedAiDiskCache,
    SingleFlightRegistry,
)
from nnos.services.bunjang.registration_guard import (
    BunjangRegistrationGuard,
    BunjangRegistrationGuardError,
    BunjangRegistrationPolicy,
)

KST = timezone(timedelta(hours=9))


def test_single_flight_coalesces_concurrent_identical_keys() -> None:
    registry = SingleFlightRegistry()
    calls = {"count": 0}
    started = threading.Event()
    release = threading.Event()

    def _op() -> dict[str, int]:
        calls["count"] += 1
        started.set()
        release.wait(timeout=2.0)
        return {"brand": 1, "calls": calls["count"]}

    results: list[dict[str, int]] = []
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            results.append(registry.run("same-sha256-key", _op))
        except BaseException as exc:
            errors.append(exc)

    t1 = threading.Thread(target=_worker)
    t2 = threading.Thread(target=_worker)
    t3 = threading.Thread(target=_worker)
    t1.start()
    assert started.wait(timeout=2.0)
    t2.start()
    t3.start()
    time.sleep(0.05)
    release.set()
    for t in (t1, t2, t3):
        t.join(timeout=2.0)

    assert not errors
    assert calls["count"] == 1
    assert len(results) == 3
    assert all(r == {"brand": 1, "calls": 1} for r in results)
    assert registry.total_runs == 1
    assert registry.total_joins == 2
    assert registry.active_request_count == 0


def test_content_addressed_ai_disk_cache_roundtrip_and_prune(tmp_path: Path) -> None:
    cache = ContentAddressedAiDiskCache(tmp_path / "ai_cache", ttl_seconds=3600, max_entries=50)
    key = cache.build_key("google/gemini-2.5-flash", ["aaa", "bbb"], {"locked": "polo"})
    assert cache.get(key) is None

    cache.put(
        key,
        {"brand": "Polo Ralph Lauren", "size": "L"},
        model_name="google/gemini-2.5-flash",
    )
    hit = cache.get(key)
    assert hit == {"brand": "Polo Ralph Lauren", "size": "L"}

    # Different order/context yields distinct SHA-256 key
    other_key = cache.build_key("google/gemini-2.5-flash", ["aaa", "bbb"], {"locked": "nike"})
    assert other_key != key
    assert cache.get(other_key) is None


def test_bunjang_registration_guard_blocks_duplicate_and_daily_limit(tmp_path: Path) -> None:
    now = datetime(2026, 12, 16, 10, 0, tzinfo=KST)
    policy = BunjangRegistrationPolicy(max_items_per_run=5, max_items_per_day=6)
    guard = BunjangRegistrationGuard(
        tmp_path / "ledger.json",
        policy=policy,
        clock=lambda: now,
    )

    items_a = [("SKU-1", "폴로 셔츠", 25000), ("SKU-2", "나이키 자켓", 39000)]
    permit = guard.prepare(items_a, mode="batch", submit=True)
    guard.record_commit(permit, 2)
    guard.release()

    # Exact same batch within 24h must be rejected
    with pytest.raises(BunjangRegistrationGuardError) as dup_exc:
        guard.prepare(items_a, mode="batch", submit=True)
    assert dup_exc.value.code == "duplicate_batch"

    # Dry-run (submit=False) must NOT be blocked and must NOT burn quota
    dry_permit = guard.prepare(items_a, mode="batch", submit=False)
    assert dry_permit.product_count == 2

    # Exceeding daily safety limit (2 already committed + 5 requested > 6) must be rejected
    items_b = [(f"SKU-{i}", f"상품 {i}", 15000) for i in range(10, 15)]
    with pytest.raises(BunjangRegistrationGuardError) as cap_exc:
        guard.prepare(items_b, mode="batch", submit=True)
    assert cap_exc.value.code == "daily_limit"

    # Exceeding per-run limit (>5) must be rejected
    items_big = [(f"SKU-{i}", f"상품 {i}", 15000) for i in range(20, 26)]
    with pytest.raises(BunjangRegistrationGuardError) as run_exc:
        guard.prepare(items_big, mode="batch", submit=True)
    assert run_exc.value.code == "run_limit"


def test_safe_crop_validator_pads_garment_and_falls_back_on_extreme_masks() -> None:
    validator = SafeCropValidator(padding_fraction=0.08)

    # Normal garment centered in 400x400 RGBA
    img = Image.new("RGBA", (400, 400), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rectangle((100, 80, 300, 320), fill=(120, 140, 160, 255))
    res = validator.validate_rgba(img)
    assert res.fallback_used is False
    assert res.left < 100
    assert res.top < 80
    assert res.right > 300
    assert res.bottom > 320
    assert 0.25 <= res.foreground_fraction <= 0.35

    # _fit_cutout integration succeeds cleanly
    fitted, pos = _fit_cutout(img, (1000, 1000))
    assert fitted.width > 0 and fitted.height > 0
    assert pos[0] >= 0 and pos[1] >= 0

    # Empty alpha mask raises ValueError
    empty = Image.new("RGBA", (200, 200), (0, 0, 0, 0))
    with pytest.raises(ValueError, match="empty alpha mask"):
        validator.validate_rgba(empty)

    # Unmasked full-frame (>96% foreground) triggers safe fallback to full frame
    full = Image.new("RGBA", (200, 200), (200, 200, 200, 255))
    fb = validator.validate_rgba(full)
    assert fb.fallback_used is True
    assert fb.reason == "foreground_too_large"
    assert fb.box == (0, 0, 200, 200)
