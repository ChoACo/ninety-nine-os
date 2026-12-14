from __future__ import annotations

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
from nnos.channels.band.post_content import band_post_body
from nnos.intelligence.optimization_ai_rewriter import OptimizationAiRewriter
from nnos.intelligence.optimization_impact import (
    AppliedImpactSummary,
    OptimizationImpactTracker,
)

from . import (
    PRIORITY_PUBLISH,
    Any,
    BandDisposalSelector,
    BandRotationRepository,
    BandRotationStatus,
    Callable,
    ChannelCode,
    ListingRepository,
    ListingStatus,
    Mapping,
    OptimizationAdvisor,
    OptimizationProposal,
    OptimizationProposalRepository,
    OutboxJobType,
    OutboxRepository,
    ProposalStatus,
    RuntimeServiceMixin,
    SkuRepository,
    SkuState,
    _band_disposal_price_range,
    datetime,
    next_band_reservation_datetime,
    remove_title_color_words,
    timedelta,
)


def kst_now() -> datetime:
    """Resolve the facade clock dynamically for existing monkeypatch callers."""
    from nnos import bootstrap

    return bootstrap.kst_now()


class OptimizationServiceMixin(RuntimeServiceMixin):
    def apply_approved_optimization_proposals(
        self,
        proposal_ids: list[str] | None = None,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Use the verified Proshop edit-mode pipeline for approved SKU changes."""
        proposals_repo = OptimizationProposalRepository(self.db)
        approved = proposals_repo.list_proposals("APPROVED")
        requested = None if proposal_ids is None else set(proposal_ids)
        candidates = [
            proposal
            for proposal in approved
            if requested is None or proposal.proposal_id in requested
        ]
        sku_ids = list(dict.fromkeys(proposal.sku_id for proposal in candidates))
        if not sku_ids:
            return {
                "applied_count": 0,
                "failed_count": 0,
                "skipped_count": 0,
                "applied_sku_ids": [],
                "applied_proposal_ids": [],
                "failed": [],
                "skipped_sku_ids": [],
            }
        result = self.push_bunjang_updates(
            sku_ids,
            progress_callback=(
                None
                if progress_callback is None
                else lambda current, total, label: progress_callback(
                    current, total, "번개 반영 중..."
                )
            ),
        )
        applied_skus = set(str(sku_id) for sku_id in result["applied_sku_ids"])
        applied_proposal_ids: list[str] = []
        skus_repo = SkuRepository(self.db)
        for proposal in candidates:
            if proposal.sku_id in applied_skus:
                sku_now = skus_repo.get_sku(proposal.sku_id)
                baseline = (
                    {
                        "views": sku_now.attributes.get("bunjang_views", 0),
                        "likes": sku_now.attributes.get("bunjang_likes", 0),
                        "price_krw": sku_now.base_list_price_krw,
                    }
                    if sku_now is not None
                    else None
                )
                proposals_repo.mark_applied(proposal.proposal_id, baseline=baseline)
                applied_proposal_ids.append(proposal.proposal_id)
        return {**result, "applied_proposal_ids": applied_proposal_ids}

    def optimization_pending_count(self) -> int:
        return OptimizationProposalRepository(self.db).pending_count()

    def optimization_approved_count(self) -> int:
        return OptimizationProposalRepository(self.db).approved_count()

    def approve_all_pending_optimization_proposals(
        self,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Approve every PENDING proposal in one operator action.

        Each proposal still walks the normal approval path so price floors and
        optimistic locks stay enforced; the SKUs are marked dirty for the next
        Bunjang edit push.
        """
        proposals = OptimizationProposalRepository(self.db)
        pending = proposals.list_proposals("PENDING")
        approved_proposal_ids: list[str] = []
        approved_sku_ids: list[str] = []
        failures: list[dict[str, str]] = []
        for index, proposal in enumerate(pending, start=1):
            try:
                result = self.approve_optimization_proposal(proposal.proposal_id)
            except Exception as exc:
                failures.append(
                    {
                        "proposal_id": proposal.proposal_id,
                        "sku_id": proposal.sku_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                if progress_callback is not None:
                    progress_callback(index, len(pending), "승인 중...")
                continue
            approved = result.get("proposal")
            if isinstance(approved, OptimizationProposal):
                approved_proposal_ids.append(approved.proposal_id)
                approved_sku_ids.append(approved.sku_id)
            if progress_callback is not None:
                progress_callback(index, len(pending), "승인 중...")
        return {
            "approved_count": len(approved_proposal_ids),
            "approved_proposal_ids": approved_proposal_ids,
            "approved_sku_ids": list(dict.fromkeys(approved_sku_ids)),
            "failed_count": len(failures),
            "failed": failures,
            "pending_count": proposals.pending_count(),
        }

    def approve_optimization_proposal(
        self,
        proposal_id: str,
        edited_payload: Mapping[str, Any] | None = None,
        *,
        apply_immediately: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Persist approved edits, mark the SKU dirty, and optionally push immediately."""
        proposals = OptimizationProposalRepository(self.db)
        proposal = proposals.get_proposal(proposal_id)
        if proposal is None or proposal.status != "PENDING":
            raise ValueError(f"Pending optimization proposal not found: {proposal_id}")
        skus = SkuRepository(self.db)
        sku = skus.get_sku(proposal.sku_id)
        if sku is None:
            raise ValueError(f"Optimization proposal SKU not found: {proposal.sku_id}")

        values: dict[str, object] = dict(proposal.proposed_payload)
        if edited_payload is not None:
            for key in ("title", "description", "hashtags", "base_list_price_krw"):
                if key in edited_payload:
                    values[key] = edited_payload[key]
        fields: dict[str, object] = {}
        changed: list[str] = []
        title = values.get("title", sku.title)
        if isinstance(title, str) and title.strip():
            safe_title = remove_title_color_words(title.strip(), sku.brand)
            if safe_title and safe_title != sku.title:
                fields["title"] = safe_title
                changed.append("title")
        description = values.get("description", sku.description)
        if isinstance(description, str) and description != sku.description:
            fields["description"] = description[:2_000]
            changed.append("description")
        raw_tags = values.get("hashtags", sku.attributes.get("hashtags", []))
        if isinstance(raw_tags, str):
            hashtags = [tag.strip().removeprefix("#") for tag in raw_tags.split(",") if tag.strip()]
        elif isinstance(raw_tags, (list, tuple)):
            hashtags = [str(tag).strip().removeprefix("#") for tag in raw_tags if str(tag).strip()]
        else:
            current_tags = sku.attributes.get("hashtags", [])
            hashtags = (
                [str(tag) for tag in current_tags]
                if isinstance(current_tags, (list, tuple))
                else []
            )
        if sku.attributes.get("hashtags", []) != hashtags:
            changed.append("tags")
        target_price = values.get("base_list_price_krw", sku.base_list_price_krw)
        if isinstance(target_price, bool) or not isinstance(target_price, int):
            raise ValueError("제안 가격은 정수 KRW여야 합니다.")
        attributes = sku.attributes
        evidence = attributes.get("bunjang_price_evidence")
        sample_count = (
            evidence.get("sample_count", 0) if isinstance(evidence, Mapping) else 0
        )
        sold_count = evidence.get("sold_count", 0) if isinstance(evidence, Mapping) else 0
        market_is_reliable = (
            isinstance(sample_count, int)
            and not isinstance(sample_count, bool)
            and isinstance(sold_count, int)
            and not isinstance(sold_count, bool)
            and (sample_count >= 5 or (sold_count >= 2 and sample_count >= 3))
        )
        low_price_floor = (
            str(attributes.get("rarity_class") or "").upper() == "CHEAP_NOBRAND"
            or sku.base_list_price_krw < 15_000
            or market_is_reliable
        )
        minimum_price = 5_000 if low_price_floor else (
            10_000
            if str(attributes.get("market_tier") or "NON_MAINSTREAM").upper()
            == "NON_MAINSTREAM"
            else 15_000
        )
        if target_price != sku.base_list_price_krw and target_price < minimum_price:
            raise ValueError(
                f"번개 가격 제안은 {minimum_price:,}원 미만으로 승인할 수 없습니다."
            )
        if target_price != sku.base_list_price_krw:
            target_price = ((target_price + 500) // 1_000) * 1_000
            target_price = max(minimum_price, target_price)
        if target_price != sku.base_list_price_krw:
            fields["base_list_price_krw"] = target_price
            fields["band_list_price_krw"] = target_price
            changed.append("price")

        attributes = dict(sku.attributes)
        attributes["hashtags"] = hashtags
        attributes["bunjang_sync_dirty"] = True
        dirty_fields_raw = attributes.get("bunjang_dirty_fields", [])
        dirty_fields = (
            [str(field) for field in dirty_fields_raw]
            if isinstance(dirty_fields_raw, list)
            else []
        )
        attributes["bunjang_dirty_fields"] = list(
            dict.fromkeys([*dirty_fields, *changed])
        )
        fields["attributes"] = attributes

        with self.db.write_transaction():
            skus.update_sku(
                sku.sku_id,
                expected_lock_version=sku.lock_version,
                **fields,
            )
            approved = proposals.approve_proposal(proposal_id, values)

        result: dict[str, Any] = {
            "proposal": approved,
            "applied": False,
            "sku_id": sku.sku_id,
            "changed_sku_ids": [sku.sku_id],
        }
        if apply_immediately:
            applied = self.apply_approved_optimization_proposals(
                [proposal_id], progress_callback=progress_callback
            )
            result["apply_result"] = applied
            result["applied"] = proposal_id in applied["applied_proposal_ids"]
        elif progress_callback is not None:
            progress_callback(1, 1, "승인 완료")
        return result

    def approve_band_disposal_reservations(
        self,
        starting_prices: dict[str, int],
        *,
        now_kst: datetime | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, object]:
        """Publish approved disposal reservations through the shell engine.

        Uncomposed legacy service objects retain the former queue-only fallback;
        production runtimes always include storage and the channel registry and
        therefore execute through ``ShellBandBridge``.
        """
        if not starting_prices:
            return {"queued_count": 0, "skipped_count": 0, "scheduled_for_kst": None}
        storage = getattr(self, "storage", None)
        registry = getattr(self, "channel_registry", None)
        if storage is not None and registry is not None:
            from nnos.channels.band.shell_bridge import ShellBandBridge

            result = ShellBandBridge(
                storage,
                self.db,
                registry,
                background_mode=bool(getattr(self, "chrome_background_mode", False)),
            ).publish_disposal_batch(
                starting_prices,
                now_kst=now_kst,
                progress_callback=progress_callback,
                background=bool(getattr(self, "chrome_background_mode", False)),
            )
            marker = getattr(self, "mark_channel_session_verified", None)
            if callable(marker):
                for account in result.get("succeeded_accounts", ()):
                    try:
                        marker("band", str(account))
                    except Exception:
                        pass
            return result
        now = now_kst or kst_now()
        target = next_band_reservation_datetime(now)
        recommendation = BandDisposalSelector(self.db, clock=now).recommend()
        candidates = {item.sku_id: item for item in recommendation.candidates}
        unknown = sorted(set(starting_prices) - set(candidates))
        if unknown:
            raise ValueError(
                "밴드 처분 대상에서 제외되었거나 최신 추천에 없는 상품: "
                + ", ".join(unknown)
            )

        repository = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        rotations = BandRotationRepository(self.db)
        outbox = OutboxRepository(self.db)
        queued_ids: list[str] = []
        base_now = now.isoformat(timespec="milliseconds")
        with self.db.write_transaction():
            for index, (sku_id, price) in enumerate(starting_prices.items()):
                candidate = candidates[sku_id]
                minimum, maximum = _band_disposal_price_range(candidate.sku.gender_target)
                if (
                    isinstance(price, bool)
                    or not isinstance(price, int)
                    or not minimum <= price <= maximum
                ):
                    raise ValueError(
                        f"{sku_id} 경매 시작가는 {minimum:,}~{maximum:,}원이어야 합니다."
                    )
                sku = repository.get_sku(sku_id)
                if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                    raise ValueError(f"예약할 수 없는 상품 상태입니다: {sku_id}")
                repository.update_sku(
                    sku_id,
                    expected_lock_version=sku.lock_version,
                    band_list_price_krw=price,
                )

                scheduled = target + timedelta(minutes=index * 2)
                account_id = "default" if index % 2 == 0 else "slot2"
                body = band_post_body(sku, price)
                payload: dict[str, Any] = {
                    "price_krw": price,
                    "scheduled_for_kst": scheduled.isoformat(timespec="seconds"),
                    "title": sku.title,
                    "body": body,
                    "extra_payload": {"disposal_sale": True},
                }
                listing = listings.create_listing(
                    sku_id=sku_id,
                    channel_code=ChannelCode.BAND,
                    account_id=account_id,
                    listed_price_krw=price,
                    listing_status=ListingStatus.DRAFT,
                    channel_payload=payload,
                )
                job, _created = outbox.enqueue(
                    idempotency_key=f"band-disposal:{sku_id}:{target.date().isoformat()}",
                    job_type=OutboxJobType.PUBLISH,
                    sku_id=sku_id,
                    listing_id=listing.listing_id,
                    channel_code=ChannelCode.BAND,
                    account_id=account_id,
                    priority=PRIORITY_PUBLISH,
                    payload=payload,
                    now=base_now,
                )
                current_rotation = rotations.get_rotation(sku_id)
                exposure_count = (
                    current_rotation.exposure_count + 1 if current_rotation is not None else 1
                )
                first_posted_at = (
                    current_rotation.first_posted_at
                    if current_rotation is not None and current_rotation.first_posted_at
                    else scheduled.isoformat(timespec="seconds")
                )
                rotation_fields: dict[str, object] = {
                    "rotation_status": BandRotationStatus.SCHEDULED,
                    "next_account_slot": "slot2" if account_id == "default" else "default",
                    "exposure_count": exposure_count,
                    "first_posted_at": first_posted_at,
                    "last_posted_at": scheduled.isoformat(timespec="seconds"),
                    "cooldown_until_kst": (scheduled + timedelta(days=14)).isoformat(
                        timespec="seconds"
                    ),
                    "expires_at_kst": (scheduled + timedelta(days=14)).isoformat(
                        timespec="seconds"
                    ),
                    "band_body_text": body,
                }
                if current_rotation is None:
                    rotations.create_rotation(
                        sku_id,
                        rotation_status=BandRotationStatus.SCHEDULED,
                        next_account_slot=str(rotation_fields["next_account_slot"]),
                        exposure_count=exposure_count,
                        first_posted_at=first_posted_at,
                        last_posted_at=str(rotation_fields["last_posted_at"]),
                        cooldown_until_kst=str(rotation_fields["cooldown_until_kst"]),
                        expires_at_kst=str(rotation_fields["expires_at_kst"]),
                        band_body_text=body,
                    )
                else:
                    rotations.update_rotation(sku_id, now=base_now, **rotation_fields)
                queued_ids.append(job.job_id)
                if progress_callback is not None:
                    progress_callback(index + 1, len(starting_prices), "밴드 예약 중...")

        return {
            "queued_count": len(queued_ids),
            "skipped_count": 0,
            "job_ids": tuple(queued_ids),
            "scheduled_for_kst": target.isoformat(timespec="seconds"),
        }

    def reject_optimization_proposal(
        self, proposal_id: str, reason: str = ""
    ) -> OptimizationProposal:
        return OptimizationProposalRepository(self.db).reject_proposal(
            proposal_id, reason
        )

    def diagnose_bunjang_optimizations(
        self,
        *,
        ignore_recent_modified: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[OptimizationProposal]:
        """Run deterministic zero-AI-cost diagnostics for active Proshop listings."""
        return OptimizationAdvisor(self.db).diagnose(
            ignore_recent_modified=ignore_recent_modified,
            progress_callback=progress_callback,
        )

    def list_optimization_proposals(
        self, status: ProposalStatus | str | None = None
    ) -> list[OptimizationProposal]:
        return OptimizationProposalRepository(self.db).list_proposals(status)

    def rewrite_optimization_proposal_with_ai(
        self,
        proposal_id: str,
        *,
        llm_caller: Callable[[str], str] | None = None,
    ) -> dict[str, Any]:
        """PR-82 Stage 2: On-demand AI rewrite of a PENDING proposal's title, tags, and copy."""
        proposals = OptimizationProposalRepository(self.db)
        proposal = proposals.get_proposal(proposal_id)
        if proposal is None or proposal.status != "PENDING":
            raise ValueError(f"Pending optimization proposal not found: {proposal_id}")
        sku = SkuRepository(self.db).get_sku(proposal.sku_id)
        if sku is None:
            raise ValueError(f"Optimization proposal SKU not found: {proposal.sku_id}")

        rewriter = OptimizationAiRewriter(llm_caller=llm_caller)
        rewrite = rewriter.rewrite(proposal, sku)
        updated_payload = dict(proposal.proposed_payload)
        updated_payload["title"] = rewrite.title
        updated_payload["hashtags"] = rewrite.hashtags
        updated_payload["description"] = rewrite.description
        updated_payload["ai_rewrite_engine"] = rewrite.engine
        updated_payload["ai_rewrite_model"] = rewrite.model

        updated = proposals.update_pending_proposed_payload(
            proposal_id,
            updated_payload,
            reason_suffix=rewrite.summary,
        )
        return {
            "proposal": updated,
            "engine": rewrite.engine,
            "model": rewrite.model,
            "summary": rewrite.summary,
        }

    def optimization_impact_summary(self) -> AppliedImpactSummary:
        """PR-82 Stage 3: Evaluate Before/After 7-day impact across APPLIED proposals."""
        return OptimizationImpactTracker(self.db, now=kst_now()).summarize()
