"""Band-native inventory panel inside the unified inventory matrix.

Backed directly by Band's own independent ledger (`BandLedgerRepository`) and
scheduled rotation queue (`BandRotationRepository`) — never borrowing Bunjang's
status model or filters.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from PyQt6.QtCore import QSize, Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.entities import KST, kst_now
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hud.thumbnail_cache import thumbnail_icon_cache
from nnos.hud.widgets.design_system import apply_unified_table_style
from nnos.ledger.band_ledger_repo import (
    BandLedgerRepository,
    format_short_band_pid,
)
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository

_BAND_NATIVE_HEADERS = (
    "사진",
    "밴드 ID",
    "밴드 상태",
    "계정",
    "상품명",
    "브랜드 · 사이즈",
    "가격",
    "댓글 / 구매자",
    "번장 연동 · 3일 정리",
    "게시 / 예약일",
)

_BAND_STATUS_LABELS = {
    "ALL": "전체",
    "RESERVED": "📅 예약",
    "REGISTERED": "🟢 등록",
    "SOLD": "✅ 판매",
}


@dataclass(frozen=True, slots=True)
class BandNativeRow:
    """One Band-native inventory item (예약 / 등록 / 판매)."""

    status_code: str  # "RESERVED" | "REGISTERED" | "SOLD"
    status_label: str
    band_pid: str
    account_id: str
    title: str
    brand: str
    size: str
    price_krw: int
    comment_summary: str
    bunjang_sync_text: str
    bunjang_cleanup_eligible: bool
    date_text: str
    thumbnail_path: str
    sku_id: str


def _parse_iso_dt(raw: object) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=KST)
        return parsed.astimezone(KST)
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").replace(tzinfo=KST)
        except ValueError:
            return None


class BandNativeInventoryPanel(QWidget):
    """Independent Naver Band inventory table with 3 simple states: 예약 · 등록 · 판매."""

    open_sku_requested = pyqtSignal(str, arguments=())
    three_core_sync_requested = pyqtSignal(arguments=())
    cleanup_3d_requested = pyqtSignal(arguments=())

    def __init__(
        self,
        db: LedgerDatabase,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._status_filter = "ALL"
        self._search_text = ""
        self._all_rows: list[BandNativeRow] = []
        self._visible_rows: list[BandNativeRow] = []
        self._status_buttons: dict[str, QPushButton] = {}
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        filter_bar = QHBoxLayout()
        filter_bar.setSpacing(6)
        for code in ("ALL", "RESERVED", "REGISTERED", "SOLD"):
            btn = QPushButton(_BAND_STATUS_LABELS[code])
            btn.setCheckable(True)
            btn.setChecked(code == "ALL")
            btn.setProperty("variant", "primary" if code == "ALL" else "subtle")
            btn.clicked.connect(
                lambda _checked=False, target=code: self.set_status_filter(target)
            )
            self._status_buttons[code] = btn
            filter_bar.addWidget(btn)
        filter_bar.addStretch(1)
        self.count_label = QLabel("밴드 원장 0건 (예약 0 · 등록 0 · 판매 0)")
        filter_bar.addWidget(self.count_label)
        layout.addLayout(filter_bar)

        self.table = QTableWidget(0, len(_BAND_NATIVE_HEADERS))
        self.table.setHorizontalHeaderLabels(list(_BAND_NATIVE_HEADERS))
        apply_unified_table_style(self.table, with_thumbnails=True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setAlternatingRowColors(True)
        self.table.setIconSize(QSize(38, 38))
        v_header = self.table.verticalHeader()
        h_header = self.table.horizontalHeader()
        if v_header is not None:
            v_header.setVisible(False)
            v_header.setDefaultSectionSize(44)
        if h_header is not None:
            h_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
            h_header.setStretchLastSection(True)
        for col, width in {
            0: 54,
            1: 92,
            2: 88,
            3: 72,
            4: 280,
            5: 135,
            6: 90,
            7: 155,
            8: 175,
            9: 105,
        }.items():
            self.table.setColumnWidth(col, width)
        self.table.cellDoubleClicked.connect(self._on_row_double_clicked)
        layout.addWidget(self.table, 1)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.three_core_sync_button = QPushButton("🔗 3코어 통합 동기화")
        self.three_core_sync_button.setToolTip(
            "밴드 판매완료 상태를 OS 통합 재고(SOLD)와 번개장터 3일 보관 일정에 반영합니다."
        )
        self.three_core_sync_button.clicked.connect(
            self.three_core_sync_requested.emit
        )
        actions.addWidget(self.three_core_sync_button)

        self.cleanup_3d_button = QPushButton("🧹 밴드 판매 3일 경과 번장 정리 (0건)")
        self.cleanup_3d_button.setToolTip(
            "밴드에서 판매완료(낙찰)된 뒤 3일간 번개장터에 숨김 보관된 상품을 "
            "번개장터에서 정리합니다. (OS 판매완료·밴드 이력은 유지)"
        )
        self.cleanup_3d_button.clicked.connect(self.cleanup_3d_requested.emit)
        actions.addWidget(self.cleanup_3d_button)

        self.refresh_button = QPushButton("🔄 새로고침")
        self.refresh_button.clicked.connect(self._on_refresh_clicked)
        actions.addWidget(self.refresh_button)
        actions.addStretch(1)
        layout.addLayout(actions)

    def set_search_text(self, text: str) -> None:
        normalized = str(text or "").strip()
        if normalized == self._search_text:
            return
        self._search_text = normalized
        self._apply_filter_and_render()

    def set_status_filter(self, status_code: str) -> None:
        normalized = str(status_code or "ALL").upper()
        if normalized not in self._status_buttons:
            normalized = "ALL"
        self._status_filter = normalized
        for code, btn in self._status_buttons.items():
            active = code == normalized
            btn.setChecked(active)
            btn.setProperty("variant", "primary" if active else "subtle")
            style = btn.style()
            if style is not None:
                style.unpolish(btn)
                style.polish(btn)
        self._apply_filter_and_render()

    def _on_refresh_clicked(self, *_args: object) -> None:
        self.reload()
        ts = kst_now().strftime("%H:%M:%S")
        base_text = self.count_label.text().split(" · 새로고침")[0]
        self.count_label.setText(f"{base_text} · 새로고침 완료 ({ts})")

    def reload(self, *_args: object) -> None:
        """Load Band-native rows directly from BandLedgerRepository & BandRotationRepository."""
        now = kst_now()
        band_repo = BandLedgerRepository(self._db)
        rotation_repo = BandRotationRepository(self._db)
        sku_repo = SkuRepository(self._db)
        listing_repo = ListingRepository(self._db)

        rows: list[BandNativeRow] = []
        seen_sku_ids: set[str] = set()

        # 1) Band-native posts (등록 / 판매)
        posts = band_repo.list_posts(days=90, now=now)
        for post in posts:
            is_sold = str(post.post_status or "").upper() == "SOLD"
            status_code = "SOLD" if is_sold else "REGISTERED"
            status_label = "✅ 판매" if is_sold else "🟢 등록"
            sku_id = str(post.linked_sku_id or "").strip()
            if sku_id:
                seen_sku_ids.add(sku_id)

            bunjang_text, cleanup_eligible = self._describe_bunjang_grace_state(
                sku_id=sku_id,
                linked_bunjang_pid=str(post.linked_bunjang_pid or ""),
                is_band_sold=is_sold,
                posted_at=str(post.posted_at or ""),
                sku_repo=sku_repo,
                listing_repo=listing_repo,
                now=now,
            )

            price_krw = int(post.sold_price_krw or post.list_price_krw or 0)
            comment_parts: list[str] = []
            if post.comment_count > 0:
                comment_parts.append(f"댓글 {post.comment_count}")
            if post.buyer_name:
                comment_parts.append(f"@{post.buyer_name}")
            elif post.winning_comment:
                comment_parts.append(post.winning_comment[:22])
            comment_summary = " · ".join(comment_parts) if comment_parts else "—"

            thumb = str(post.thumbnail_path or post.linked_sku_thumbnail or "").strip()
            rows.append(
                BandNativeRow(
                    status_code=status_code,
                    status_label=status_label,
                    band_pid=format_short_band_pid(post.band_pid),
                    account_id=str(post.account_id or "default"),
                    title=str(post.title or post.linked_sku_title or ""),
                    brand=str(post.brand or ""),
                    size=str(post.size or ""),
                    price_krw=price_krw,
                    comment_summary=comment_summary,
                    bunjang_sync_text=bunjang_text,
                    bunjang_cleanup_eligible=cleanup_eligible,
                    date_text=str(post.posted_at or "")[:10],
                    thumbnail_path=thumb,
                    sku_id=sku_id,
                )
            )

        # 2) Scheduled Band reservations (예약)
        for rotation in rotation_repo.list_scheduled_rotations(limit=200):
            if rotation.sku_id in seen_sku_ids:
                continue
            sku = sku_repo.get_sku(rotation.sku_id)
            if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                continue
            bunjang_pid = ""
            for listing in listing_repo.list_for_sku(sku.sku_id):
                if (
                    listing.channel_code == ChannelCode.BUNJANG
                    and listing.remote_listing_id
                    and listing.listing_status != ListingStatus.DELISTED
                ):
                    bunjang_pid = str(listing.remote_listing_id)
                    break
            bunjang_text = (
                f"⚡ 번장 #{bunjang_pid} 연동" if bunjang_pid else "밴드 단독 예약"
            )
            thumb = ""
            raw_photos = sku.attributes.get("local_photo_paths")
            if isinstance(raw_photos, list) and raw_photos:
                thumb = str(raw_photos[0] or "")
            rows.append(
                BandNativeRow(
                    status_code="RESERVED",
                    status_label="📅 예약",
                    band_pid="예약 대기",
                    account_id=str(rotation.next_account_slot or "default"),
                    title=str(sku.title or ""),
                    brand=str(sku.brand or ""),
                    size=str(sku.size or ""),
                    price_krw=int(sku.base_list_price_krw or 0),
                    comment_summary="게시 예정",
                    bunjang_sync_text=bunjang_text,
                    bunjang_cleanup_eligible=False,
                    date_text=str(rotation.updated_at or "")[:10],
                    thumbnail_path=thumb,
                    sku_id=sku.sku_id,
                )
            )

        self._all_rows = rows
        self._apply_filter_and_render()

    @staticmethod
    def _describe_bunjang_grace_state(
        *,
        sku_id: str,
        linked_bunjang_pid: str,
        is_band_sold: bool,
        posted_at: str,
        sku_repo: SkuRepository,
        listing_repo: ListingRepository,
        now: datetime,
    ) -> tuple[str, bool]:
        if not sku_id and not linked_bunjang_pid:
            return "밴드 단독", False
        sku = sku_repo.get_sku(sku_id) if sku_id else None
        active_bj_listing = None
        has_any_bj_listing = False
        if sku_id:
            for listing in listing_repo.list_for_sku(sku_id):
                if listing.channel_code == ChannelCode.BUNJANG and listing.remote_listing_id:
                    has_any_bj_listing = True
                    if listing.listing_status != ListingStatus.DELISTED:
                        active_bj_listing = listing
                        break
        pid = (
            str(active_bj_listing.remote_listing_id)
            if active_bj_listing is not None
            else linked_bunjang_pid
        )
        if sku is not None and bool(sku.attributes.get("bunjang_deleted_after_3d")):
            return "번장 3일 경과 정리 완료", False
        if has_any_bj_listing and active_bj_listing is None:
            return "번장 정리 완료", False
        if not pid:
            return "밴드 단독", False
        if not is_band_sold:
            if (
                sku is not None
                and bool(sku.attributes.get("bunjang_hidden"))
            ):
                return f"⚡ 번장 #{pid} · 숨김", False
            return f"⚡ 번장 #{pid} · 판매중", False

        # Band-sold item still linked to an active/hidden Bunjang listing -> 3-day grace window
        attrs: dict[str, Any] = dict(sku.attributes) if sku is not None else {}
        eligible_dt = _parse_iso_dt(attrs.get("bunjang_delete_eligible_at"))
        if eligible_dt is None:
            sold_dt = _parse_iso_dt(attrs.get("band_sold_at")) or _parse_iso_dt(posted_at)
            if sold_dt is not None:
                eligible_dt = sold_dt + timedelta(days=3)
        if eligible_dt is not None and now >= eligible_dt:
            return f"🧹 3일 경과 정리 대상 (#{pid})", True
        if eligible_dt is not None:
            remain_hours = max(1, int((eligible_dt - now).total_seconds() // 3600))
            remain_days = max(1, (remain_hours + 23) // 24)
            return f"🔒 숨김 보관 D-{remain_days}일 (#{pid})", False
        return f"🔒 숨김 보관 중 (#{pid})", False

    def _apply_filter_and_render(self) -> None:
        counts = {"ALL": len(self._all_rows), "RESERVED": 0, "REGISTERED": 0, "SOLD": 0}
        cleanup_eligible_count = 0
        for row in self._all_rows:
            counts[row.status_code] = counts.get(row.status_code, 0) + 1
            if row.bunjang_cleanup_eligible:
                cleanup_eligible_count += 1

        for code, btn in self._status_buttons.items():
            btn.setText(f"{_BAND_STATUS_LABELS[code]} ({counts.get(code, 0):,})")

        self.cleanup_3d_button.setText(
            f"🧹 밴드 판매 3일 경과 번장 정리 ({cleanup_eligible_count:,}건)"
        )
        self.cleanup_3d_button.setProperty(
            "variant", "primary" if cleanup_eligible_count > 0 else "subtle"
        )
        style = self.cleanup_3d_button.style()
        if style is not None:
            style.unpolish(self.cleanup_3d_button)
            style.polish(self.cleanup_3d_button)

        needle = self._search_text.casefold()
        filtered: list[BandNativeRow] = []
        for row in self._all_rows:
            if self._status_filter != "ALL" and row.status_code != self._status_filter:
                continue
            if needle:
                haystack = " ".join(
                    (row.band_pid, row.title, row.brand, row.size, row.comment_summary)
                ).casefold()
                if needle not in haystack:
                    continue
            filtered.append(row)

        self._visible_rows = filtered
        self.count_label.setText(
            f"밴드 원장 {len(filtered):,}건 · "
            f"예약 {counts['RESERVED']:,} · 등록 {counts['REGISTERED']:,} · "
            f"판매 {counts['SOLD']:,}"
        )

        self.table.setRowCount(len(filtered))
        icon_cache = thumbnail_icon_cache()
        for r_idx, row in enumerate(filtered):
            thumb_item = QTableWidgetItem()
            if row.thumbnail_path:
                icon = icon_cache.icon(row.thumbnail_path)
                if icon is not None:
                    thumb_item.setIcon(icon)
            self.table.setItem(r_idx, 0, thumb_item)

            self.table.setItem(r_idx, 1, QTableWidgetItem(row.band_pid))

            status_item = QTableWidgetItem(row.status_label)
            if row.status_code == "SOLD":
                status_item.setForeground(QColor("#22c55e"))
            elif row.status_code == "RESERVED":
                status_item.setForeground(QColor("#f59e0b"))
            else:
                status_item.setForeground(QColor("#60a5fa"))
            self.table.setItem(r_idx, 2, status_item)

            self.table.setItem(r_idx, 3, QTableWidgetItem(row.account_id))
            self.table.setItem(r_idx, 4, QTableWidgetItem(row.title))
            brand_size = " · ".join(p for p in (row.brand, row.size) if p) or "—"
            self.table.setItem(r_idx, 5, QTableWidgetItem(brand_size))

            price_item = QTableWidgetItem(
                f"{row.price_krw:,}원" if row.price_krw > 0 else "—"
            )
            price_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self.table.setItem(r_idx, 6, price_item)

            self.table.setItem(r_idx, 7, QTableWidgetItem(row.comment_summary))

            bj_item = QTableWidgetItem(row.bunjang_sync_text)
            if row.bunjang_cleanup_eligible:
                bj_item.setForeground(QColor("#f59e0b"))
            self.table.setItem(r_idx, 8, bj_item)

            self.table.setItem(r_idx, 9, QTableWidgetItem(row.date_text))

    def _on_row_double_clicked(self, row_index: int, _col: int) -> None:
        if 0 <= row_index < len(self._visible_rows):
            sku_id = self._visible_rows[row_index].sku_id
            if sku_id:
                self.open_sku_requested.emit(sku_id)

    def set_actions_enabled(self, enabled: bool) -> None:
        self.three_core_sync_button.setEnabled(enabled)
        self.cleanup_3d_button.setEnabled(enabled)
        self.refresh_button.setEnabled(enabled)
