"""PR-69 regressions: retired legacy manual buttons stay hidden and out of layouts."""

from __future__ import annotations

import ast
from pathlib import Path


def test_retired_legacy_buttons_removed_from_layouts() -> None:
    """Verify deprecated manual maintenance/refresh/settlement buttons are not added to layouts."""
    imv_src = Path("src/nnos/hud/views/inventory_matrix_view.py").read_text(
        encoding="utf-8"
    )
    bt_src = Path("src/nnos/hud/views/inventory_matrix_band_tab.py").read_text(
        encoding="utf-8"
    )
    bn_src = Path("src/nnos/hud/views/band_native_inventory_panel.py").read_text(
        encoding="utf-8"
    )
    dv_src = Path("src/nnos/hud/views/dashboard_view.py").read_text(encoding="utf-8")

    # Syntax check for all 4 modified views
    for src in (imv_src, bt_src, bn_src, dv_src):
        ast.parse(src)

    # 1) Unified inventory bar: 4 retired buttons excluded from layout
    assert "actions.addWidget(self.audit_inventory_button)" not in imv_src
    assert "actions.addWidget(self.three_core_sync_button)" not in imv_src
    assert "actions.addWidget(self.repair_metadata_button)" not in imv_src
    assert "actions.addWidget(self.strip_phrases_button)" not in imv_src
    assert 'QPushButton("🔄 현황 새로고침")' not in imv_src

    # 2) Band tab top bar: 5 retired buttons excluded from layout + 3-day label
    assert "controls.addWidget(self.band_repair_button)" not in bt_src
    assert "controls.addWidget(self.band_crosslink_button)" not in bt_src
    assert "controls.addWidget(self.band_cleanup_3d_button)" not in bt_src
    assert "controls.addWidget(self.band_settlement_button)" not in bt_src
    assert "controls.addWidget(self.band_refresh_button)" not in bt_src
    assert "🔄 밴드 최신화 (최근 3일 증분)" in bt_src

    # 3) Band native inventory panel: 3 retired buttons excluded from layout
    assert "actions.addWidget(self.three_core_sync_button)" not in bn_src
    assert "actions.addWidget(self.cleanup_3d_button)" not in bn_src
    assert "actions.addWidget(self.refresh_button)" not in bn_src

    # 4) Dashboard view: 3d cleanup & manual full refresh excluded from layout
    assert "self.band_cleanup_3d_button.setVisible(False)" in dv_src
    assert "self.dashboard_refresh_button.setVisible(False)" in dv_src
    assert "🟢 밴드 최신화 (최근 3일)" in dv_src
