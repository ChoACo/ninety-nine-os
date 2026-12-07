from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from nnos.budget import (
    DEGRADED_80_ROLE_MODELS,
    DEGRADED_80_THRESHOLD_MICRO_USD,
    NORMAL_FAILOVER_MODEL,
    NORMAL_ROLE_MODELS,
    WEEKLY_BUCKET_LIMIT_MICRO_USD,
    BudgetExhaustedError,
    BudgetGovernor,
    compute_token_cost_micro_usd,
)
from nnos.domain.entities import KST
from nnos.domain.enums import BudgetBucket, BudgetMode, SettlementStatus
from nnos.intelligence import (
    HttpTransport,
    ImagePayload,
    OpenRouterClient,
    OpenRouterHttpError,
    OpenRouterSchemaError,
    OpenRouterTransportError,
    role_schema,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.unit_of_work import LedgerUnitOfWork


class RecordingMockTransport(HttpTransport):
    """Thread-safe injectable ``HttpTransport`` verifying SQLite transaction isolation."""

    def __init__(self, db: LedgerDatabase) -> None:
        self._db = db
        self._lock = threading.Lock()
        self.calls: list[dict[str, Any]] = []
        self.scripted_outcomes: list[Mapping[str, Any] | BaseException] = []
        self.default_response: Mapping[str, Any] = {
            "model": "google/gemini-2.5-flash-lite",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "brand": "폴로 랄프 로렌 / POLO RALPH LAUREN",
                                "size": "M",
                                "size_evidence": "목택 보조탭 M",
                                "category": "셔츠",
                            },
                            ensure_ascii=False,
                        )
                    },
                }
            ],
            "usage": {
                "prompt_tokens": 500,
                "completion_tokens": 100,
                "cost": "0.000090",
            },
        }

    def post_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        # Architecture invariant: HTTP I/O must NEVER run inside an open SQLite transaction
        assert self._db.has_active_transaction() is False, (
            "HTTP call executed while current thread held an active SQLite transaction!"
        )
        with self._lock:
            self.calls.append(
                {
                    "url": url,
                    "headers": dict(headers),
                    "payload": json.loads(json.dumps(payload)),
                    "timeout_sec": timeout_sec,
                }
            )
            outcome = (
                self.scripted_outcomes.pop(0)
                if self.scripted_outcomes
                else self.default_response
            )

        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def test_intake_and_ops_buckets_are_enforced_independently(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger" / "dual_bucket.sqlite3"
    with LedgerDatabase(db_path) as db:
        uow = LedgerUnitOfWork(db)
        sku = uow.register_sku(
            sku_code="NN-BDG-0001",
            content_uid="uid_bdg_0001",
            actor="test",
            sourcing_cost_krw=5_000,
            base_list_price_krw=35_000,
            band_list_price_krw=12_000,
        )
        governor = BudgetGovernor(db)

        # Spend $4.95 (4_950_000 micro_usd) in INTAKE bucket
        lease_intake = governor.acquire_lease(
            bucket=BudgetBucket.INTAKE,
            role="vision",
            estimated_cost_micro_usd=2_500_000,
            sku_id=sku.sku_id,
        )
        assert lease_intake.mode == BudgetMode.NORMAL
        governor.settle_lease(
            lease_intake,
            provider_reported_micro_usd=4_950_000,
            prompt_tokens=1_000,
            completion_tokens=400,
        )

        # Next $0.05 (50_000 micro_usd) in INTAKE reaches 100% ($5.00) -> BLOCKED_100
        with pytest.raises(BudgetExhaustedError) as exc_info:
            governor.acquire_lease(
                bucket=BudgetBucket.INTAKE,
                role="vision",
                estimated_cost_micro_usd=50_000,
                sku_id=sku.sku_id,
            )
        assert exc_info.value.bucket == BudgetBucket.INTAKE
        assert exc_info.value.limit_micro_usd == WEEKLY_BUCKET_LIMIT_MICRO_USD

        # Meanwhile OPS bucket remains completely untouched at $0 / NORMAL mode
        status = governor.get_weekly_status()
        assert status[BudgetBucket.INTAKE].settled == 4_950_000
        assert status[BudgetBucket.INTAKE].reserved == 0
        assert status[BudgetBucket.INTAKE].blocked_count == 1
        assert status[BudgetBucket.OPS].settled == 0
        assert status[BudgetBucket.OPS].reserved == 0
        assert status[BudgetBucket.OPS].utilization_ratio == 0.0
        assert status[BudgetBucket.OPS].mode == BudgetMode.NORMAL

        # OPS can still acquire normal leases and spend up to its own $5.00 cap independently
        ops_lease = governor.acquire_lease(
            bucket=BudgetBucket.OPS,
            role="research",
            estimated_cost_micro_usd=1_500_000,
            allow_web_plugin=True,
            sku_id=sku.sku_id,
        )
        assert ops_lease.mode == BudgetMode.NORMAL
        assert ops_lease.effective_model == NORMAL_ROLE_MODELS["research"]
        assert ops_lease.allow_web_plugin is True

        status_after = governor.get_weekly_status()
        assert status_after[BudgetBucket.OPS].reserved == 1_500_000
        assert status_after[BudgetBucket.INTAKE].settled == 4_950_000


def test_79_to_80_percent_boundary_forces_degraded_model_and_disables_web_plugin(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "ledger" / "threshold_80.sqlite3"
    with LedgerDatabase(db_path) as db:
        governor = BudgetGovernor(db)
        transport = RecordingMockTransport(db)
        transport.default_response = {
            "model": "google/gemini-2.5-flash",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {
                                "listings": [
                                    {
                                        "title": "버버리 노바체크 셔츠 M",
                                        "price": 85000,
                                        "url": "https://bunjang.co.kr/products/1",
                                    }
                                ]
                            },
                            ensure_ascii=False,
                        )
                    },
                }
            ],
            "usage": {"prompt_tokens": 300, "completion_tokens": 80, "cost": "0.000290"},
        }
        client = OpenRouterClient(
            api_key="sk-or-v1-test-key",
            governor=governor,
            transport=transport,
            rate_limit_backoff_sec=0.0,
        )

        # Pre-settle OPS bucket to 3_950_000 micro_usd = 79.0% of $5.00 (below 4_000_000 = 80.0%)
        seed_lease = governor.acquire_lease(
            bucket=BudgetBucket.OPS,
            role="research",
            estimated_cost_micro_usd=1_000_000,
        )
        governor.settle_lease(seed_lease, provider_reported_micro_usd=3_950_000)

        snap_79 = governor.get_bucket_status(BudgetBucket.OPS)
        assert snap_79.settled == 3_950_000
        assert snap_79.utilization_bps == 7_900
        assert snap_79.mode == BudgetMode.NORMAL

        # At 79.0%, a call whose (settled + reserved + estimated) < 4_000_000 stays NORMAL
        res_normal = client.call_role(
            "research",
            "버버리 노바체크 셔츠 중고 시세 검색 #1",
            bucket=BudgetBucket.OPS,
            allow_web_plugin=True,
            max_tokens=1_000,
        )
        assert res_normal.mode == BudgetMode.NORMAL
        assert len(transport.calls) == 1
        normal_payload = transport.calls[0]["payload"]
        assert normal_payload["model"] == NORMAL_ROLE_MODELS["research"]
        assert normal_payload["max_tokens"] == 1_000
        assert normal_payload.get("plugins") == [{"id": "web", "max_results": 3}]
        assert normal_payload["response_format"] == {"type": "json_object"}

        # Advance OPS settled spend to exactly 3_990_000 (79.8%) so next call crosses >= 80.0%
        bridge_lease = governor.acquire_lease(
            bucket=BudgetBucket.OPS,
            role="research",
            estimated_cost_micro_usd=5_000,
        )
        assert bridge_lease.mode == BudgetMode.NORMAL
        # Bring total settled to 4_000_000 (exact 80.0% threshold = DEGRADED_80_THRESHOLD_MICRO_USD)
        delta_to_80 = DEGRADED_80_THRESHOLD_MICRO_USD - (
            governor.get_bucket_status(BudgetBucket.OPS).settled
        )
        governor.settle_lease(bridge_lease, provider_reported_micro_usd=delta_to_80)

        snap_80 = governor.get_bucket_status(BudgetBucket.OPS)
        assert snap_80.settled == DEGRADED_80_THRESHOLD_MICRO_USD
        assert snap_80.utilization_bps == 8_000
        assert snap_80.utilization_ratio == pytest.approx(0.80)
        assert snap_80.mode == BudgetMode.DEGRADED_80

        # Next call (uncached prompt #2) MUST be forced into DEGRADED_80:
        # ultra-low-cost model, allow_web_plugin=False (no "plugins"), and reduced max_tokens
        res_degraded = client.call_role(
            "research",
            "버버리 노바체크 셔츠 중고 시세 검색 #2",
            bucket=BudgetBucket.OPS,
            allow_web_plugin=True,
            max_tokens=1_000,
        )
        assert res_degraded.mode == BudgetMode.DEGRADED_80
        assert len(transport.calls) == 2
        degraded_payload = transport.calls[1]["payload"]
        assert degraded_payload["model"] == DEGRADED_80_ROLE_MODELS["research"]
        assert degraded_payload["model"] != NORMAL_ROLE_MODELS["research"]
        assert "plugins" not in degraded_payload
        assert degraded_payload["max_tokens"] == 500


def test_multithreaded_burst_never_exceeds_five_dollar_ceiling(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger" / "burst_concurrency.sqlite3"
    worker_count = 24
    per_call_estimate = 300_000  # $0.30 -> at most 16 calls ($4.80) fit under >= $5.00 block

    with LedgerDatabase(db_path) as db:
        governor = BudgetGovernor(db)
        barrier = threading.Barrier(worker_count)
        stop_monitor = threading.Event()
        observed_committed: list[int] = []

        def monitor_committed() -> None:
            while not stop_monitor.is_set():
                snap = governor.get_bucket_status(BudgetBucket.INTAKE)
                observed_committed.append(snap.settled + snap.reserved)

        monitor = threading.Thread(target=monitor_committed, daemon=True)
        monitor.start()

        def worker_task(idx: int) -> str:
            barrier.wait(timeout=10)
            try:
                lease = governor.acquire_lease(
                    bucket=BudgetBucket.INTAKE,
                    role="anchor" if idx % 2 == 0 else "writing",
                    estimated_cost_micro_usd=per_call_estimate,
                )
            except BudgetExhaustedError:
                return "BLOCKED"

            # Settle half immediately with actual cost <= reserved, keep half reserved until end
            if idx % 2 == 0:
                governor.settle_lease(
                    lease,
                    provider_reported_micro_usd=per_call_estimate,
                    prompt_tokens=600,
                    completion_tokens=200,
                )
                return f"SETTLED:{lease.mode.value}"
            return f"RESERVED:{lease.mode.value}"

        try:
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                futures = [pool.submit(worker_task, idx) for idx in range(worker_count)]
                outcomes = [f.result() for f in as_completed(futures)]
        finally:
            stop_monitor.set()
            monitor.join(timeout=5)

        blocked_outcomes = [o for o in outcomes if o == "BLOCKED"]
        granted_outcomes = [o for o in outcomes if o != "BLOCKED"]

        assert len(granted_outcomes) == 16  # 16 * 300_000 = 4_800_000 < 5_000_000
        assert len(blocked_outcomes) == 8  # 4_800_000 + 300_000 = 5_100_000 >= 5_000_000

        # Check that every live snapshot during burst stayed <= $5.00 (5_000_000 micro_usd)
        assert all(val <= WEEKLY_BUCKET_LIMIT_MICRO_USD for val in observed_committed)

        final_snap = governor.get_bucket_status(BudgetBucket.INTAKE)
        assert final_snap.settled + final_snap.reserved == 4_800_000
        assert final_snap.settled + final_snap.reserved <= WEEKLY_BUCKET_LIMIT_MICRO_USD
        assert final_snap.blocked_count == 8

        # Ramp-up modes: 13 NORMAL (<= 3.9M < 4.0M) and 3 DEGRADED_80 (4.2M, 4.5M, 4.8M)
        normal_cnt = sum(1 for o in granted_outcomes if o.endswith(":NORMAL"))
        degraded_cnt = sum(1 for o in granted_outcomes if o.endswith(":DEGRADED_80"))
        assert normal_cnt == 13
        assert degraded_cnt == 3


def test_cache_hit_zero_cost_phash_and_release_lease_on_http_failure(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger" / "cache_and_release.sqlite3"
    with LedgerDatabase(db_path) as db:
        governor = BudgetGovernor(db)
        transport = RecordingMockTransport(db)
        client = OpenRouterClient(
            api_key="sk-or-v1-test-key",
            governor=governor,
            transport=transport,
            max_attempts=2,
            rate_limit_backoff_sec=0.0,
        )

        # Verify band schema includes required size_evidence
        band_schema = role_schema("band")
        assert "size_evidence" in band_schema["properties"]
        assert "size_evidence" in band_schema["required"]

        img_v1 = ImagePayload.from_bytes(b"raw-jpeg-bytes-v1", phash_hex="a1b2c3d4e5f60718")
        # Re-encoded bytes (different SHA-256) with identical perceptual hash (phash)
        img_v2_reencoded = ImagePayload.from_bytes(
            b"recompressed-jpeg-bytes-v2", phash_hex="a1b2c3d4e5f60718"
        )
        assert img_v1.sha256_hex != img_v2_reencoded.sha256_hex

        # 1) First call misses cache -> 1 HTTP call -> settles via pricing_table when cost omitted
        transport.scripted_outcomes.append(
            {
                "model": "google/gemini-2.5-flash-lite",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "brand": "라코스테 / LACOSTE",
                                    "size": "100",
                                    "size_evidence": "목택 FR 4 / US M (100)",
                                    "category": "피케 반팔티",
                                },
                                ensure_ascii=False,
                            )
                        },
                    }
                ],
                "usage": {"prompt_tokens": 1_000, "completion_tokens": 500},
            }
        )
        first = client.call_role("band", "밴드 요약 추출", images=[img_v1])
        expected_cost = compute_token_cost_micro_usd(
            "google/gemini-2.5-flash-lite",
            prompt_tokens=1_000,
            completion_tokens=500,
        )
        assert expected_cost == 300  # (1000*100_000 + 500*400_000) / 1_000_000 = 300 micro_usd
        assert first.from_cache is False
        assert first.actual_micro_usd == 300
        assert first.data["size_evidence"] == "목택 FR 4 / US M (100)"
        assert len(transport.calls) == 1

        # 2) Exact SHA-256 cache hit -> $0 recorded, HTTP transport NOT called
        second = client.call_role("band", "밴드 요약 추출", images=[img_v1])
        assert second.from_cache is True
        assert second.mode == BudgetMode.CACHE_HIT
        assert second.actual_micro_usd == 0
        assert second.data == first.data
        assert len(transport.calls) == 1

        # 3) Auxiliary phash cache hit on re-encoded bytes -> $0 recorded, HTTP NOT called
        third = client.call_role("band", "밴드 요약 추출", images=[img_v2_reencoded])
        assert third.from_cache is True
        assert third.mode == BudgetMode.CACHE_HIT
        assert third.actual_micro_usd == 0
        assert third.data == first.data
        assert len(transport.calls) == 1

        snap_after_hits = governor.get_bucket_status(BudgetBucket.INTAKE)
        assert snap_after_hits.settled == 300
        assert snap_after_hits.reserved == 0
        assert snap_after_hits.cache_hit_count == 2

        # 4) Network timeout failure -> release_lease restores reserved budget to 0 immediately
        transport.scripted_outcomes.append(OpenRouterTransportError("read timed out"))
        with pytest.raises(OpenRouterTransportError, match="timed out"):
            client.call_role("band", "미캐시 타임아웃 테스트 프롬프트", images=[img_v1])

        snap_after_fail = governor.get_bucket_status(BudgetBucket.INTAKE)
        assert snap_after_fail.settled == 300
        assert snap_after_fail.reserved == 0

        with db.read_connection() as conn:
            released_rows = conn.execute(
                "SELECT settlement_status, actual_micro_usd, error_detail "
                "FROM api_usage_log WHERE settlement_status = ?;",
                (SettlementStatus.RELEASED.value,),
            ).fetchall()
        assert len(released_rows) == 1
        assert int(released_rows[0]["actual_micro_usd"]) == 0
        assert "timed out" in str(released_rows[0]["error_detail"])

        # 5) HTTP 402 reduces max_tokens by half and 429 fails over to fallback model
        transport.scripted_outcomes.extend(
            [
                OpenRouterHttpError(402, "Insufficient credits for max_tokens"),
                OpenRouterHttpError(429, "Rate limit exceeded"),
                {
                    "model": NORMAL_FAILOVER_MODEL,
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {
                                "content": json.dumps(
                                    {
                                        "brand": "스투시",
                                        "size": "L",
                                        "size_evidence": "목택 L",
                                        "category": "반팔 티셔츠",
                                    },
                                    ensure_ascii=False,
                                )
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 400, "completion_tokens": 80, "cost": "0.000288"},
                },
            ]
        )
        recovered = client.call_role("band", "402 및 429 복구 검증", max_tokens=400)
        assert recovered.model == NORMAL_FAILOVER_MODEL
        assert recovered.actual_micro_usd == 288
        # Last two calls used reduced max_tokens (200) and final call used fallback model
        assert transport.calls[-2]["payload"]["max_tokens"] == 200
        assert transport.calls[-1]["payload"]["max_tokens"] == 200
        assert transport.calls[-1]["payload"]["model"] == NORMAL_FAILOVER_MODEL
        assert "provider" not in transport.calls[-1]["payload"]
        assert governor.get_bucket_status(BudgetBucket.INTAKE).reserved == 0

        # 6) Missing size_evidence in band JSON is rejected by strict validation (never cached)
        bad_response = {
            "model": "google/gemini-2.5-flash-lite",
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": json.dumps(
                            {"brand": "나이키", "size": "XL", "category": "맨투맨"},
                            ensure_ascii=False,
                        )
                    },
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 40, "cost": "0.000026"},
        }
        transport.scripted_outcomes.extend([bad_response, bad_response])
        with pytest.raises(OpenRouterSchemaError):
            client.call_role("band", "스키마 누락 차단 검증")


def test_kst_sunday_2359_to_monday_0000_rollover_resets_weekly_buckets(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger" / "kst_rollover.sqlite3"
    # 2026-12-06 is Sunday (2026-W49); 2026-12-07 00:00:00 KST is Monday (2026-W50)
    current_kst = datetime(2026, 12, 6, 23, 59, 59, tzinfo=KST)

    def fake_clock() -> datetime:
        return current_kst

    with LedgerDatabase(db_path) as db:
        governor = BudgetGovernor(db, clock=fake_clock)

        # Exhaust INTAKE at Sunday 23:59:59 KST
        sunday_lease = governor.acquire_lease(
            bucket=BudgetBucket.INTAKE,
            role="writing",
            estimated_cost_micro_usd=2_000_000,
        )
        assert sunday_lease.week_key_kst == "2026-W49"
        governor.settle_lease(sunday_lease, provider_reported_micro_usd=4_980_000)

        with pytest.raises(BudgetExhaustedError):
            governor.acquire_lease(
                bucket=BudgetBucket.INTAKE,
                role="writing",
                estimated_cost_micro_usd=50_000,
            )

        sunday_snap = governor.get_bucket_status(BudgetBucket.INTAKE)
        assert sunday_snap.week_key_kst == "2026-W49"
        assert sunday_snap.settled == 4_980_000
        assert sunday_snap.mode == BudgetMode.DEGRADED_80
        assert sunday_snap.blocked_count == 1

        # Roll clock forward by 1 second -> Monday 00:00:00 KST (2026-W50)
        current_kst = datetime(2026, 12, 7, 0, 0, 0, tzinfo=KST)

        monday_status = governor.get_weekly_status()
        monday_intake = monday_status[BudgetBucket.INTAKE]
        assert monday_intake.week_key_kst == "2026-W50"
        assert monday_intake.settled == 0
        assert monday_intake.reserved == 0
        assert monday_intake.utilization_ratio == 0.0
        assert monday_intake.utilization_bps == 0
        assert monday_intake.mode == BudgetMode.NORMAL
        assert monday_intake.cache_hit_count == 0
        assert monday_intake.blocked_count == 0

        # Fresh lease in new week succeeds in NORMAL mode
        monday_lease = governor.acquire_lease(
            bucket=BudgetBucket.INTAKE,
            role="writing",
            estimated_cost_micro_usd=50_000,
        )
        assert monday_lease.week_key_kst == "2026-W50"
        assert monday_lease.mode == BudgetMode.NORMAL
        assert monday_lease.effective_model == NORMAL_ROLE_MODELS["writing"]
