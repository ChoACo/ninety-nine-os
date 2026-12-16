"""Dual-bucket KST weekly ``BudgetGovernor`` ($5 ``intake`` + $5 ``ops``)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from nnos.budget.cache_store import (
    AiCacheStore,
    CacheHit,
    _resolve_existing_sku_id,
)
from nnos.budget.pricing_table import (
    WEEKLY_BUCKET_LIMIT_MICRO_USD,
    compute_token_cost_micro_usd,
    estimate_call_cost_micro_usd,
    resolve_role_model,
    usd_to_micro_usd,
    validate_role,
)
from nnos.domain.entities import generate_id, kst_now, kst_week_key
from nnos.domain.enums import BudgetBucket, BudgetMode, SettlementStatus
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.errors import LedgerError
from nnos.ledger.time_utils import as_kst, kst_iso


class BudgetError(LedgerError):
    """Base error for ``BudgetGovernor`` operations."""


class BudgetExhaustedError(BudgetError):
    """Raised when ``(settled + reserved + estimated) >= 100%`` of a weekly bucket."""

    def __init__(
        self,
        *,
        bucket: BudgetBucket,
        week_key_kst: str,
        settled_micro_usd: int,
        reserved_micro_usd: int,
        estimated_micro_usd: int,
        limit_micro_usd: int,
        usage_id: str,
    ) -> None:
        self.bucket = bucket
        self.week_key_kst = week_key_kst
        self.settled_micro_usd = settled_micro_usd
        self.reserved_micro_usd = reserved_micro_usd
        self.estimated_micro_usd = estimated_micro_usd
        self.limit_micro_usd = limit_micro_usd
        self.usage_id = usage_id
        projected = settled_micro_usd + reserved_micro_usd + estimated_micro_usd
        super().__init__(
            f"Weekly budget exhausted for bucket={bucket.value!r} ({week_key_kst}): "
            f"settled={settled_micro_usd} + reserved={reserved_micro_usd} + "
            f"estimated={estimated_micro_usd} = {projected} >= limit={limit_micro_usd} micro_usd"
        )


class BudgetLeaseStateError(BudgetError):
    """Raised when settling or mutating an ``ExecutionLease`` in an invalid state."""


@dataclass(frozen=True, slots=True)
class ExecutionLease:
    """Pre-flight budget reservation required before any external OpenRouter HTTP call."""

    usage_id: str
    week_key_kst: str
    bucket: BudgetBucket
    role: str
    requested_model: str
    effective_model: str
    mode: BudgetMode
    reserved_micro_usd: int
    max_tokens: int
    allow_web_plugin: bool
    sku_id: str | None = None
    cache_key: str | None = None
    created_at: str = ""


@dataclass(frozen=True, slots=True)
class SettlementRecord:
    """Result of settling an ``ExecutionLease`` after an OpenRouter response."""

    usage_id: str
    week_key_kst: str
    bucket: BudgetBucket
    mode: BudgetMode
    actual_model: str
    prompt_tokens: int
    completion_tokens: int
    reserved_micro_usd: int
    actual_micro_usd: int
    cached: bool
    settled_at: str


@dataclass(frozen=True, slots=True)
class BucketSnapshot:
    """Weekly utilization snapshot for HUD gauges and diagnostics."""

    bucket: BudgetBucket
    week_key_kst: str
    limit_micro_usd: int
    settled: int
    reserved: int
    utilization_ratio: float
    utilization_bps: int
    mode: BudgetMode
    cache_hit_count: int
    blocked_count: int = 0

    @property
    def settled_micro_usd(self) -> int:
        return self.settled

    @property
    def reserved_micro_usd(self) -> int:
        return self.reserved

    @property
    def committed_micro_usd(self) -> int:
        return self.settled + self.reserved

    @property
    def remaining_micro_usd(self) -> int:
        return max(0, self.limit_micro_usd - (self.settled + self.reserved))


def _degraded_max_tokens(requested_max_tokens: int) -> int:
    """Reduce output token ceiling under ``DEGRADED_80`` mode."""
    if requested_max_tokens <= 1:
        return 1
    return max(1, requested_max_tokens // 2)


class BudgetGovernor:
    """Atomic SQLite WAL coordinator for dual-bucket ($5 intake / $5 ops) weekly AI spend."""

    def __init__(
        self,
        db: LedgerDatabase,
        *,
        cache_store: AiCacheStore | None = None,
        intake_limit_micro_usd: int = WEEKLY_BUCKET_LIMIT_MICRO_USD,
        ops_limit_micro_usd: int = WEEKLY_BUCKET_LIMIT_MICRO_USD,
        clock: Callable[[], datetime] = kst_now,
    ) -> None:
        if intake_limit_micro_usd <= 0 or ops_limit_micro_usd <= 0:
            raise ValueError("Bucket limits must be positive integer micro_usd amounts")
        self._db = db
        self._clock = clock
        self._cache_store = cache_store or AiCacheStore(db, clock=clock)
        self._limits: dict[BudgetBucket, int] = {
            BudgetBucket.INTAKE: int(intake_limit_micro_usd),
            BudgetBucket.OPS: int(ops_limit_micro_usd),
        }

    @property
    def cache_store(self) -> AiCacheStore:
        return self._cache_store

    def has_active_transaction(self) -> bool:
        """Expose whether the current thread holds an uncommitted SQLite transaction."""
        return self._db.has_active_transaction()

    def bucket_limit_micro_usd(self, bucket: BudgetBucket | str) -> int:
        return self._limits[BudgetBucket(bucket)]

    def degraded_threshold_micro_usd(self, bucket: BudgetBucket | str) -> int:
        limit = self.bucket_limit_micro_usd(bucket)
        return (limit * 80) // 100

    def _effective_now(self, now: datetime | str | None = None) -> datetime:
        return as_kst(now) if now is not None else as_kst(self._clock())

    def lookup_cache(
        self,
        cache_key: str,
        *,
        role: str,
        bucket: BudgetBucket | str | None = None,
        phash: str | Sequence[str] | None = None,
        prompt: str = "",
        extra_context: Mapping[str, Any] | str | None = None,
        sku_id: str | None = None,
        now: datetime | str | None = None,
    ) -> CacheHit | None:
        """Query ``AiCacheStore`` and record ``CACHE_HIT`` (``0 micro_usd``) on hit."""
        return self._cache_store.get(
            cache_key,
            role=role,
            bucket=bucket,
            phash=phash,
            prompt=prompt,
            extra_context=extra_context,
            sku_id=sku_id,
            record_usage=True,
            now=now,
        )

    def acquire_lease(
        self,
        *,
        bucket: BudgetBucket | str,
        role: str,
        estimated_cost_micro_usd: int | None = None,
        prompt_tokens_estimate: int = 1_000,
        max_tokens: int = 1_800,
        image_count: int = 0,
        allow_web_plugin: bool = False,
        sku_id: str | None = None,
        cache_key: str | None = None,
        now: datetime | str | None = None,
    ) -> ExecutionLease:
        """Atomically verify weekly bucket headroom and reserve an ``ExecutionLease``."""
        resolved_bucket = BudgetBucket(bucket)
        validated_role = validate_role(role)
        if max_tokens <= 0:
            raise ValueError("max_tokens must be a positive integer")
        if estimated_cost_micro_usd is not None and (
            isinstance(estimated_cost_micro_usd, bool) or estimated_cost_micro_usd < 0
        ):
            raise ValueError("estimated_cost_micro_usd must be a non-negative integer")

        now_dt = self._effective_now(now)
        now_iso = kst_iso(now_dt)
        week_key = kst_week_key(now_dt)

        limit_micro_usd = self._limits[resolved_bucket]
        threshold_80_micro_usd = (limit_micro_usd * 80) // 100
        requested_model = resolve_role_model(validated_role, BudgetMode.NORMAL)

        if estimated_cost_micro_usd is not None:
            normal_estimated = int(estimated_cost_micro_usd)
        else:
            normal_estimated = estimate_call_cost_micro_usd(
                requested_model,
                estimated_prompt_tokens=prompt_tokens_estimate,
                max_completion_tokens=max_tokens,
                image_count=image_count,
                allow_web_plugin=allow_web_plugin,
            )

        blocked_error: BudgetExhaustedError | None = None
        lease: ExecutionLease | None = None

        with self._db.write_transaction() as conn:
            totals_row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN settlement_status = 'SETTLED'
                                      THEN actual_micro_usd ELSE 0 END), 0) AS settled_sum,
                    COALESCE(SUM(CASE WHEN settlement_status = 'RESERVED'
                                      THEN reserved_micro_usd ELSE 0 END), 0) AS reserved_sum
                FROM api_usage_log
                WHERE week_key_kst = ? AND bucket = ?;
                """,
                (week_key, resolved_bucket.value),
            ).fetchone()

            settled_sum = int(totals_row["settled_sum"])
            reserved_sum = int(totals_row["reserved_sum"])
            committed_sum = settled_sum + reserved_sum

            fk_sku_id = _resolve_existing_sku_id(conn, sku_id)
            usage_id = generate_id("use")

            projected_normal = committed_sum + normal_estimated
            if committed_sum < threshold_80_micro_usd and projected_normal < threshold_80_micro_usd:
                mode = BudgetMode.NORMAL
                effective_model = requested_model
                effective_allow_web = bool(allow_web_plugin)
                effective_max_tokens = int(max_tokens)
                reserved_amount = normal_estimated
            else:
                degraded_model = resolve_role_model(validated_role, BudgetMode.DEGRADED_80)
                degraded_max_tokens = _degraded_max_tokens(max_tokens)
                if estimated_cost_micro_usd is not None:
                    degraded_estimated = int(estimated_cost_micro_usd)
                else:
                    degraded_estimated = estimate_call_cost_micro_usd(
                        degraded_model,
                        estimated_prompt_tokens=prompt_tokens_estimate,
                        max_completion_tokens=degraded_max_tokens,
                        image_count=image_count,
                        allow_web_plugin=False,
                    )

                projected_degraded = committed_sum + degraded_estimated
                if committed_sum >= limit_micro_usd or projected_degraded >= limit_micro_usd:
                    conn.execute(
                        """
                        INSERT INTO api_usage_log (
                            usage_id, week_key_kst, bucket, sku_id, role,
                            requested_model, actual_model, budget_mode, settlement_status,
                            cache_key, prompt_tokens, completion_tokens,
                            reserved_micro_usd, actual_micro_usd, latency_ms,
                            error_detail, created_at, settled_at
                        ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 0, 0, 0, 0, 0, ?, ?, ?);
                        """,
                        (
                            usage_id,
                            week_key,
                            resolved_bucket.value,
                            fk_sku_id,
                            validated_role,
                            requested_model,
                            BudgetMode.BLOCKED_100.value,
                            SettlementStatus.RELEASED.value,
                            cache_key,
                            "Weekly bucket 100% ceiling reached",
                            now_iso,
                            now_iso,
                        ),
                    )
                    blocked_error = BudgetExhaustedError(
                        bucket=resolved_bucket,
                        week_key_kst=week_key,
                        settled_micro_usd=settled_sum,
                        reserved_micro_usd=reserved_sum,
                        estimated_micro_usd=degraded_estimated,
                        limit_micro_usd=limit_micro_usd,
                        usage_id=usage_id,
                    )
                else:
                    mode = BudgetMode.DEGRADED_80
                    effective_model = degraded_model
                    effective_allow_web = False
                    effective_max_tokens = degraded_max_tokens
                    reserved_amount = degraded_estimated

            if blocked_error is None:
                conn.execute(
                    """
                    INSERT INTO api_usage_log (
                        usage_id, week_key_kst, bucket, sku_id, role,
                        requested_model, actual_model, budget_mode, settlement_status,
                        cache_key, prompt_tokens, completion_tokens,
                        reserved_micro_usd, actual_micro_usd, latency_ms,
                        error_detail, created_at, settled_at
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, 0, 0, ?, 0, 0, '', ?, NULL);
                    """,
                    (
                        usage_id,
                        week_key,
                        resolved_bucket.value,
                        fk_sku_id,
                        validated_role,
                        requested_model,
                        mode.value,
                        SettlementStatus.RESERVED.value,
                        cache_key,
                        reserved_amount,
                        now_iso,
                    ),
                )
                lease = ExecutionLease(
                    usage_id=usage_id,
                    week_key_kst=week_key,
                    bucket=resolved_bucket,
                    role=validated_role,
                    requested_model=requested_model,
                    effective_model=effective_model,
                    mode=mode,
                    reserved_micro_usd=reserved_amount,
                    max_tokens=effective_max_tokens,
                    allow_web_plugin=effective_allow_web,
                    sku_id=fk_sku_id,
                    cache_key=cache_key,
                    created_at=now_iso,
                )

        if blocked_error is not None:
            raise blocked_error
        assert lease is not None
        return lease

    def settle_lease(
        self,
        lease: ExecutionLease,
        *,
        actual_model: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        provider_reported_cost_usd: str | int | Decimal | float | None = None,
        provider_reported_micro_usd: int | None = None,
        latency_ms: int = 0,
        response_payload: Mapping[str, Any] | None = None,
        cache_key: str | None = None,
        phash: str | Sequence[str] | None = None,
        prompt_for_phash: str = "",
        extra_cache_context: Mapping[str, Any] | str | None = None,
        now: datetime | str | None = None,
    ) -> SettlementRecord:
        """Settle a ``RESERVED`` lease with actual cost and optionally populate cache."""
        if prompt_tokens < 0 or completion_tokens < 0 or latency_ms < 0:
            raise ValueError("Token counts and latency_ms must be non-negative integers")

        resolved_model = (actual_model or lease.effective_model).strip()
        if provider_reported_micro_usd is not None:
            if isinstance(provider_reported_micro_usd, bool) or provider_reported_micro_usd < 0:
                raise ValueError("provider_reported_micro_usd must be a non-negative integer")
            actual_micro_usd = int(provider_reported_micro_usd)
        elif provider_reported_cost_usd is not None:
            actual_micro_usd = usd_to_micro_usd(provider_reported_cost_usd)
        else:
            actual_micro_usd = compute_token_cost_micro_usd(
                resolved_model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
            )

        now_iso = kst_iso(self._effective_now(now))
        target_cache_key = (cache_key if cache_key is not None else lease.cache_key) or None
        cached = False

        with self._db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT settlement_status FROM api_usage_log WHERE usage_id = ?;",
                (lease.usage_id,),
            ).fetchone()
            if existing is None:
                raise BudgetLeaseStateError(f"Unknown ExecutionLease usage_id={lease.usage_id!r}")
            current_status = str(existing["settlement_status"])
            if current_status != SettlementStatus.RESERVED.value:
                raise BudgetLeaseStateError(
                    f"Cannot settle lease {lease.usage_id!r} in status {current_status!r}"
                )

            conn.execute(
                """
                UPDATE api_usage_log
                SET actual_model = ?,
                    settlement_status = ?,
                    cache_key = COALESCE(?, cache_key),
                    prompt_tokens = ?,
                    completion_tokens = ?,
                    actual_micro_usd = ?,
                    latency_ms = ?,
                    settled_at = ?
                WHERE usage_id = ?;
                """,
                (
                    resolved_model,
                    SettlementStatus.SETTLED.value,
                    target_cache_key,
                    int(prompt_tokens),
                    int(completion_tokens),
                    actual_micro_usd,
                    int(latency_ms),
                    now_iso,
                    lease.usage_id,
                ),
            )

            if response_payload is not None and target_cache_key:
                AiCacheStore.put_in_tx(
                    conn,
                    cache_key=target_cache_key,
                    role=lease.role,
                    model_id=resolved_model,
                    response=response_payload,
                    phash=phash,
                    prompt=prompt_for_phash,
                    extra_context=extra_cache_context,
                    created_at=now_iso,
                )
                cached = True

        return SettlementRecord(
            usage_id=lease.usage_id,
            week_key_kst=lease.week_key_kst,
            bucket=lease.bucket,
            mode=lease.mode,
            actual_model=resolved_model,
            prompt_tokens=int(prompt_tokens),
            completion_tokens=int(completion_tokens),
            reserved_micro_usd=lease.reserved_micro_usd,
            actual_micro_usd=actual_micro_usd,
            cached=cached,
            settled_at=now_iso,
        )

    def release_lease(
        self,
        lease: ExecutionLease,
        *,
        error_detail: str = "",
        latency_ms: int = 0,
        now: datetime | str | None = None,
    ) -> None:
        """Release an unbilled ``RESERVED`` lease so reserved headroom returns immediately."""
        if latency_ms < 0:
            raise ValueError("latency_ms must be non-negative")
        now_iso = kst_iso(self._effective_now(now))

        with self._db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT settlement_status FROM api_usage_log WHERE usage_id = ?;",
                (lease.usage_id,),
            ).fetchone()
            if existing is None:
                raise BudgetLeaseStateError(f"Unknown ExecutionLease usage_id={lease.usage_id!r}")
            current_status = str(existing["settlement_status"])
            if current_status == SettlementStatus.RELEASED.value:
                return
            if current_status != SettlementStatus.RESERVED.value:
                raise BudgetLeaseStateError(
                    f"Cannot release lease {lease.usage_id!r} in status {current_status!r}"
                )

            conn.execute(
                """
                UPDATE api_usage_log
                SET settlement_status = ?,
                    actual_micro_usd = 0,
                    latency_ms = ?,
                    error_detail = ?,
                    settled_at = ?
                WHERE usage_id = ?;
                """,
                (
                    SettlementStatus.RELEASED.value,
                    int(latency_ms),
                    error_detail[:1_000],
                    now_iso,
                    lease.usage_id,
                ),
            )

    def get_bucket_status(
        self,
        bucket: BudgetBucket | str,
        *,
        now: datetime | str | None = None,
    ) -> BucketSnapshot:
        """Return the weekly utilization snapshot for a single ``BudgetBucket``."""
        resolved_bucket = BudgetBucket(bucket)
        return self.get_weekly_status(now=now)[resolved_bucket]

    def get_weekly_status(
        self,
        *,
        now: datetime | str | None = None,
    ) -> dict[BudgetBucket, BucketSnapshot]:
        """Return HUD gauge snapshots for both ``intake`` and ``ops`` buckets."""
        now_dt = self._effective_now(now)
        week_key = kst_week_key(now_dt)

        raw_stats: dict[BudgetBucket, tuple[int, int, int, int]] = {
            BudgetBucket.INTAKE: (0, 0, 0, 0),
            BudgetBucket.OPS: (0, 0, 0, 0),
        }

        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT
                    bucket,
                    COALESCE(SUM(CASE WHEN settlement_status = 'SETTLED'
                                      THEN actual_micro_usd ELSE 0 END), 0) AS settled_sum,
                    COALESCE(SUM(CASE WHEN settlement_status = 'RESERVED'
                                      THEN reserved_micro_usd ELSE 0 END), 0) AS reserved_sum,
                    COALESCE(SUM(CASE WHEN budget_mode = 'CACHE_HIT'
                                      THEN 1 ELSE 0 END), 0) AS cache_hits,
                    COALESCE(SUM(CASE WHEN budget_mode = 'BLOCKED_100'
                                      THEN 1 ELSE 0 END), 0) AS blocked_cnt
                FROM api_usage_log
                WHERE week_key_kst = ?
                GROUP BY bucket;
                """,
                (week_key,),
            ).fetchall()

        for row in rows:
            b_enum = BudgetBucket(str(row["bucket"]))
            raw_stats[b_enum] = (
                int(row["settled_sum"]),
                int(row["reserved_sum"]),
                int(row["cache_hits"]),
                int(row["blocked_cnt"]),
            )

        snapshots: dict[BudgetBucket, BucketSnapshot] = {}
        for b_enum in (BudgetBucket.INTAKE, BudgetBucket.OPS):
            limit = self._limits[b_enum]
            threshold_80 = (limit * 80) // 100
            settled_sum, reserved_sum, cache_hits, blocked_cnt = raw_stats[b_enum]
            committed = settled_sum + reserved_sum

            if committed >= limit:
                mode = BudgetMode.BLOCKED_100
            elif committed >= threshold_80:
                mode = BudgetMode.DEGRADED_80
            else:
                mode = BudgetMode.NORMAL

            utilization_bps = (committed * 10_000) // limit
            utilization_ratio = committed / limit

            snapshots[b_enum] = BucketSnapshot(
                bucket=b_enum,
                week_key_kst=week_key,
                limit_micro_usd=limit,
                settled=settled_sum,
                reserved=reserved_sum,
                utilization_ratio=utilization_ratio,
                utilization_bps=utilization_bps,
                mode=mode,
                cache_hit_count=cache_hits,
                blocked_count=blocked_cnt,
            )

        return snapshots
