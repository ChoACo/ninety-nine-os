"""Damine 21:00 comment close, 21:05 winner mention, and event-driven reopen service."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from nnos.domain.entities import kst_now

logger = logging.getLogger(__name__)


def check_damine_unconfirmed_and_maybe_reopen(
    daemon: Any,
    store_id: str,
    *,
    trigger_sync: bool = True,
    source: str = "2105_auto",
) -> dict[str, Any]:
    """Run Band sold sync, check today's unconfirmed winners, and reopen iff 0 remain."""
    from nnos.domain.damine_lockout import BAND_PERMISSION_ALL_MEMBERS

    with daemon._lock:
        runtime = daemon._runtimes.get(store_id)
    if runtime is None:
        return {"ok": False, "error": f"Unknown store_id: {store_id}"}

    sync_ok = True
    sync_error = ""
    if trigger_sync:
        sync_fn = (
            getattr(runtime, "import_band_incremental_ledger", None)
            or getattr(runtime, "sync_band_sold", None)
            or getattr(runtime, "run_band_scan", None)
        )
        if callable(sync_fn):
            try:
                with daemon._acquire_channel_session_lock(store_id, "band", "default"):
                    if getattr(sync_fn, "__name__", "") == "import_band_incremental_ledger":
                        sync_fn(days=2, background=True)
                    else:
                        sync_fn(days=1)
            except TypeError:
                try:
                    sync_fn()
                except Exception as exc:
                    sync_ok = False
                    sync_error = f"{type(exc).__name__}: {exc}"
            except Exception as exc:
                sync_ok = False
                sync_error = f"{type(exc).__name__}: {exc}"

    today_prefix = kst_now().date().isoformat()
    q_info = daemon.list_damine_winner_review_queue(store_id, include_resolved=False)
    pending_items = list(q_info.get("items") or [])
    today_pending_review = sum(
        1
        for item in pending_items
        if str(item.get("review_id") or "").startswith(today_prefix)
        or str(item.get("created_at") or "").startswith(today_prefix)
    )
    pending_review = int(q_info.get("pending_count") or 0)
    if q_info.get("unconfirmed_count_available") is False or (
        "unconfirmed_sold_count" in q_info
        and q_info.get("unconfirmed_sold_count") is None
    ):
        alert_payload = {
            "source": source,
            "pending_count": today_pending_review,
            "historical_pending_count": pending_review,
            "unconfirmed_sold_count": None,
            "total_unconfirmed_count": None,
            "message": (
                "미확인 판매 건수를 확인할 수 없어 댓글 재오픈을 보류했습니다. "
                "원장 상태를 확인해 주세요."
            ),
        }
        daemon._event_bus.publish(
            "damine_unconfirmed_winner_alert", "damine", alert_payload
        )
        return {
            "ok": False,
            "reopened": False,
            "reason": "UNCONFIRMED_COUNT_UNAVAILABLE",
            "sync_ok": sync_ok,
            "sync_error": sync_error,
            **alert_payload,
        }

    unconfirmed_sold = int(q_info.get("unconfirmed_sold_count") or 0)
    total_unconfirmed = today_pending_review + unconfirmed_sold

    if total_unconfirmed > 0:
        alert_payload = {
            "source": source,
            "pending_count": today_pending_review,
            "historical_pending_count": pending_review,
            "unconfirmed_sold_count": unconfirmed_sold,
            "total_unconfirmed_count": total_unconfirmed,
            "message": (
                f"당일 미확인 낙찰자 {total_unconfirmed}건"
                f"(수동확인 {today_pending_review}건)이 남아 "
                "댓글 오픈이 보류되었습니다. 확인 후 처리해 주세요 (22:00 비상 자동 오픈)."
            ),
        }
        daemon._event_bus.publish("damine_unconfirmed_winner_alert", "damine", alert_payload)
        return {
            "ok": True,
            "reopened": False,
            "reason": "UNCONFIRMED_WINNERS_PENDING",
            "sync_ok": sync_ok,
            "sync_error": sync_error,
            **alert_payload,
        }

    reopen_res = daemon.set_damine_band_comment_permission(
        store_id,
        target_label=BAND_PERMISSION_ALL_MEMBERS,
    )
    reopened = bool(isinstance(reopen_res, dict) and reopen_res.get("ok", True))
    if reopened:
        daemon._record_damine_comment_open_done(
            store_id,
            {"permission": BAND_PERMISSION_ALL_MEMBERS, "source": source},
        )
        daemon._event_bus.publish(
            "closing_result",
            "damine",
            {
                "source": source,
                "reopened": True,
                "message": (
                    "낙찰 멘션·판매완료 동기화 완료(미확인 0건) → "
                    "다미네 밴드 댓글 자동 오픈 완료"
                ),
            },
        )
    return {
        "ok": reopened,
        "reopened": reopened,
        "sync_ok": sync_ok,
        "sync_error": sync_error,
        "total_unconfirmed_count": 0,
        "reopen_result": reopen_res,
    }


def is_damine_2105_priority_window(daemon: Any, now: Any | None = None) -> bool:
    """Return True during 21:04~21:15 KST while Damine's 21:05 mention run is still pending."""
    with daemon._lock:
        runtime = daemon._runtimes.get("damine")
    if runtime is None:
        return False
    current = now if now is not None else kst_now()
    if current.hour != 21 or not (4 <= current.minute <= 15):
        return False

    today_key = current.date().isoformat()
    from nnos.domain.enums import SchedulerTaskStatus
    from nnos.ledger.checkpoint_repo import CheckpointRepository

    try:
        cp = CheckpointRepository(runtime.db).get_checkpoint("damine_winner_mention_2105")
        if (
            cp is not None
            and cp.last_planned_for_date == today_key
            and cp.status == SchedulerTaskStatus.SUCCEEDED
        ):
            return False
    except Exception:
        pass
    return True


def maybe_run_damine_2105_winner_mentions(daemon: Any) -> bool:
    """Server-owned 21:05 KST automatic closing winner-mention scheduler for Damine."""
    with daemon._lock:
        runtime = daemon._runtimes.get("damine")
        active_thread = daemon._damine_mention_thread
        retry_after = daemon._damine_mention_retry_after
    if runtime is None:
        return False
    if active_thread is not None and active_thread.is_alive():
        return False
    if time.monotonic() < retry_after:
        return False

    now = kst_now()
    if now.hour != 21 or not (5 <= now.minute <= 55):
        return False

    today_key = now.date().isoformat()
    from nnos.domain.enums import SchedulerTaskStatus
    from nnos.ledger.checkpoint_repo import CheckpointRepository

    try:
        cp = CheckpointRepository(runtime.db).get_checkpoint("damine_winner_mention_2105")
        if (
            cp is not None
            and cp.last_planned_for_date == today_key
            and cp.status == SchedulerTaskStatus.SUCCEEDED
        ):
            return False
    except Exception:
        logger.warning("Failed checking 21:05 mention checkpoint", exc_info=True)

    def _worker() -> None:
        completed_scan = False
        fatal_error = False
        summary: dict[str, Any] = {}
        started_iso = kst_now().isoformat(timespec="seconds")
        logger.info("[damine-2105] starting auto winner mentions at %s", started_iso)
        try:
            summary = daemon.run_damine_auto_close_winner_mentions(
                "damine",
                dry_run=False,
                max_posts=600,
                max_posts_per_account=120,
                max_tabs=2,
                use_uploader_urls=True,
            )
            scanned_cnt = int(summary.get("scanned_today_posts") or 0)
            acted_cnt = (
                int(summary.get("posted") or 0)
                + int(summary.get("skipped") or 0)
                + int(summary.get("queued_review") or 0)
                + int(summary.get("failed") or 0)
            )
            if summary.get("error") or (scanned_cnt == 0 and acted_cnt == 0):
                fatal_error = True
                completed_scan = False
                summary = {
                    **summary,
                    "error": str(
                        summary.get("error")
                        or "당일 게시글 스캔 0건 (비정상 빈 스캔 — 60초 후 자동 재시도)"
                    ),
                }
                logger.warning(
                    "[damine-2105] suspicious empty/error scan detected; "
                    "deferring reopen and scheduling 60s retry: %s",
                    summary.get("error"),
                )
            else:
                completed_scan = True
            logger.info(
                "[damine-2105] scan finished: scanned=%s posted=%s skipped=%s "
                "review=%s failed=%s ties=%s",
                summary.get("scanned_today_posts"),
                summary.get("posted"),
                summary.get("skipped"),
                summary.get("queued_review"),
                summary.get("failed"),
                summary.get("tie_count", 0),
            )
            tie_events = list(summary.get("tie_events") or ())
            if tie_events:
                tie_lines = [
                    str(ev.get("tie_summary") or "")
                    for ev in tie_events[:5]
                    if ev.get("tie_summary")
                ]
                tie_msg = " / ".join(tie_lines) or f"동일 최고가 선착순 처리 {len(tie_events)}건"
                daemon._append_live_op(
                    source="band",
                    kind="damine_tie_break",
                    message=f"[동가 선착순 적용] {tie_msg}",
                    store_id="damine",
                )
                daemon._event_bus.publish(
                    "damine_tie_break_applied",
                    "damine",
                    {
                        "count": len(tie_events),
                        "events": tie_events,
                        "message": tie_msg,
                    },
                )
            if int(summary.get("failed") or 0) > 0:
                for item in summary.get("details") or ():
                    if str(item.get("status") or "") == "FAILED":
                        fail_url = str(item.get("post_url") or "").strip()
                        post_uid = (
                            fail_url.rstrip("/").rsplit("/", 1)[-1] if fail_url else "unknown"
                        )
                        orig_title = str(item.get("title") or "").strip()
                        display_title = (
                            orig_title
                            if orig_title
                            else f"[멘션 실패 재확인] {item.get('buyer_nickname') or ''}".strip()
                        )
                        daemon._upsert_damine_review_item(
                            "damine",
                            {
                                "review_id": f"{today_key}-fail-{post_uid}",
                                "status": "PENDING",
                                "post_url": fail_url,
                                "title": display_title,
                                "starting_price_krw": int(
                                    item.get("starting_price_krw")
                                    or item.get("winning_price_krw")
                                    or 0
                                ),
                                "suggested_buyer": str(item.get("buyer_nickname") or ""),
                                "suggested_price_krw": int(item.get("winning_price_krw") or 0),
                                "review_reason": (
                                    f"자동 멘션 실패: {item.get('error') or '확인 필요'}"
                                ),
                                "candidates": list(item.get("candidates") or []),
                                "extracted_comments": list(
                                    item.get("extracted_comments") or []
                                ),
                                "created_at": kst_now().isoformat(),
                            },
                        )
            if completed_scan and not fatal_error:
                reopen_summary = daemon._check_damine_unconfirmed_and_maybe_reopen(
                    "damine",
                    trigger_sync=True,
                    source="2105_auto",
                )
                summary["reopen_gate"] = reopen_summary
        except Exception as exc:
            fatal_error = True
            logger.warning("Damine 21:05 auto winner mention failed: %s", exc, exc_info=True)
            summary = {"error": f"{type(exc).__name__}: {exc}"}
        finally:
            with daemon._lock:
                daemon._damine_mention_thread = None
                if fatal_error or not completed_scan:
                    daemon._damine_mention_retry_after = time.monotonic() + 60.0
                else:
                    daemon._damine_mention_retry_after = 0.0
            finished_iso = kst_now().isoformat(timespec="seconds")
            checkpoint_detail = (
                {k: v for k, v in summary.items() if k != "details"}
                if isinstance(summary, dict)
                else {}
            )
            try:
                CheckpointRepository(runtime.db).upsert_checkpoint(
                    "damine_winner_mention_2105",
                    status=(
                        SchedulerTaskStatus.SUCCEEDED
                        if completed_scan and not fatal_error
                        else SchedulerTaskStatus.FAILED
                    ),
                    last_planned_for_date=(
                        today_key if completed_scan and not fatal_error else ""
                    ),
                    last_started_at=started_iso,
                    last_succeeded_at=(
                        finished_iso if completed_scan and not fatal_error else None
                    ),
                    detail=checkpoint_detail,
                )
            except Exception:
                logger.warning("Failed to record 21:05 mention checkpoint", exc_info=True)
            daemon._event_bus.publish("damine_winner_mention_finished", "damine", summary)

    thread = threading.Thread(
        target=_worker,
        name="hub-damine-2105-mentions",
        daemon=True,
    )
    with daemon._lock:
        daemon._damine_mention_thread = thread
    thread.start()
    return True


def maybe_run_damine_comment_permission(daemon: Any) -> bool:
    """Server-owned Damine 21:00 close / 22:00 emergency reopen Pre-Arm & Fire scheduler."""
    from nnos.domain.damine_lockout import damine_band_comment_plan

    with daemon._lock:
        runtime = daemon._runtimes.get("damine")
        active_thread = daemon._damine_permission_thread
        retry_after = daemon._damine_permission_retry_after
    if runtime is None:
        return False
    if active_thread is not None and active_thread.is_alive():
        return False
    if time.monotonic() < retry_after:
        return False

    plan = damine_band_comment_plan(
        kst_now(),
        daemon._damine_comment_completed_dates(runtime),
    )
    if plan is None:
        return False
    checkpoint_key, target_label, execute_at_kst = plan
    command = getattr(runtime, "set_band_comment_permission", None)
    if not callable(command):
        return False

    def _worker() -> None:
        from nnos.domain.enums import SchedulerTaskStatus
        from nnos.ledger.checkpoint_repo import CheckpointRepository

        now = kst_now()
        succeeded = False
        detail: dict[str, Any] = {"permission": target_label, "owner": "hub_server"}
        ch_lock = None
        ch_acquired = False
        try:
            get_lock = getattr(daemon, "_get_channel_session_lock", None)
            if callable(get_lock):
                ch_lock = get_lock("damine", "band", "default")
                ch_acquired = bool(ch_lock.acquire(timeout=8.0))
                if not ch_acquired:
                    logger.warning(
                        "[damine-2100] channel lock busy >8s; proceeding with "
                        "priority bypass for '%s'",
                        target_label,
                    )
            res = command(
                target_label,
                background=True,
                execute_at_kst=execute_at_kst,
            )
            succeeded = True
            if isinstance(res, dict):
                detail["changed"] = bool(res.get("changed"))
                detail["already_set"] = bool(res.get("already_set"))
                if res.get("fired_at_kst"):
                    detail["fired_at_kst"] = str(res["fired_at_kst"])
                if res.get("verified_at_kst"):
                    detail["verified_at_kst"] = str(res["verified_at_kst"])
            with daemon._lock:
                daemon._damine_permission_retry_after = 0.0
        except Exception as exc:
            detail["error"] = f"{type(exc).__name__}: {exc}"
            with daemon._lock:
                daemon._damine_permission_retry_after = time.monotonic() + 5.0
            logger.warning("Server Damine 21:00/22:00 permission failed: %s", exc)
        finally:
            if ch_lock is not None and ch_acquired:
                try:
                    ch_lock.release()
                except Exception:
                    pass
            try:
                cp_repo = CheckpointRepository(runtime.db)
                prev_cp = cp_repo.get_checkpoint(checkpoint_key)
                prev_date = (
                    str(prev_cp.last_planned_for_date or "") if prev_cp is not None else ""
                )
                finished_now = kst_now().isoformat(timespec="seconds")
                cp_repo.upsert_checkpoint(
                    checkpoint_key,
                    status=(
                        SchedulerTaskStatus.SUCCEEDED
                        if succeeded
                        else SchedulerTaskStatus.FAILED
                    ),
                    last_planned_for_date=now.date().isoformat() if succeeded else prev_date,
                    last_started_at=now.isoformat(timespec="seconds"),
                    last_succeeded_at=(finished_now if succeeded else None),
                    detail=detail,
                )
            except Exception:
                logger.debug("Damine permission checkpoint save failed", exc_info=True)
            msg = (
                f"다미네 밴드 댓글 권한 [{target_label}] 완료"
                if succeeded
                else f"다미네 밴드 댓글 권한 [{target_label}] 실패: {detail.get('error', '')}"
            )
            daemon._append_live_op(
                source="band",
                kind="damine_comment_permission",
                message=msg,
                store_id="damine",
            )
            daemon._event_bus.publish(
                "damine_comment_permission",
                "damine",
                {"ok": succeeded, "target_label": target_label, "detail": detail},
            )
            with daemon._lock:
                daemon._damine_permission_thread = None

    thread = threading.Thread(
        target=_worker,
        name="nnos-hub-damine-permission",
        daemon=True,
    )
    with daemon._lock:
        daemon._damine_permission_thread = thread
    thread.start()
    return True
