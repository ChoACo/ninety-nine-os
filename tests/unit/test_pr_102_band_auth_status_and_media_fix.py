"""PR-102 unit tests: media_vault rebase, accurate Band login status, and no-referrer PWA."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PIL import Image

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.media_proxy import resolve_safe_media_path


def test_resolve_safe_media_path_rebases_media_vault_cross_drive(tmp_path: Path) -> None:
    app_root = tmp_path / "data"
    vault = app_root / "media_vault"
    vault.mkdir(parents=True)
    img_path = vault / "781397633a23ae4b_1200.jpg"
    Image.new("RGB", (16, 16), color=(10, 20, 30)).save(img_path, format="JPEG")

    resolved = resolve_safe_media_path(
        r"D:\OS\data\media_vault\781397633a23ae4b_1200.jpg",
        [app_root],
    )
    assert resolved == img_path.resolve()


def test_probe_band_accounts_does_not_mark_unverified_as_connected() -> None:
    rt = MagicMock()
    rt.db = MagicMock()
    rt.open_channel_login.side_effect = [
        "로그인됨 · 전용 Chrome 실행 중",
        "로그인 필요 (인증 화면 대기)",
    ]
    daemon = HeadlessHubDaemon(runtimes={"damine": rt}, engines={"damine": MagicMock()})
    accounts = daemon._probe_band_accounts(rt)
    assert accounts[0]["connected"] is True
    assert accounts[1]["connected"] is False

    rt.open_channel_login.side_effect = [
        "로그인 미확인 (세션 검증 필요)",
        "로그인 미확인 (전용 Chrome 대기)",
    ]
    accounts2 = daemon._probe_band_accounts(rt)
    assert accounts2[0]["connected"] is False
    assert accounts2[1]["connected"] is False


def test_shell_bridge_account_status_checks_auth_wall_and_verified(tmp_path: Path) -> None:
    from nnos.channels.band.shell_band.band_accounts import BandAccount
    from nnos.channels.band.shell_bridge import ShellBandBridge

    storage = SimpleNamespace(app_root=tmp_path)
    bridge = ShellBandBridge.__new__(ShellBandBridge)
    bridge.storage = storage

    acct_unverified = BandAccount(id="slot2", name="계정 2", logged_in=None)
    fake_session = MagicMock()
    fake_session.profile = tmp_path / "band" / "slot2" / "chrome-profile"
    fake_session.status.return_value = {
        "connected": True,
        "auth_wall": True,
        "logged_in_page": False,
    }
    bridge.accounts_store = MagicMock()
    bridge.accounts_store.load.return_value = [acct_unverified]
    bridge.accounts_store.session.return_value = fake_session

    with patch("nnos.channels.band.shell_bridge.SecureStore") as mock_store:
        mock_store.return_value.get.return_value = None
        assert "로그인 필요" in bridge.account_status(2)

        fake_session.status.return_value = {
            "connected": True,
            "auth_wall": False,
            "logged_in_page": False,
        }
        assert "미확인" in bridge.account_status(2)

        fake_session.status.return_value = {
            "connected": True,
            "auth_wall": False,
            "logged_in_page": True,
        }
        assert "로그인됨" in bridge.account_status(2)


def test_pwa_index_sets_no_referrer_for_images() -> None:
    html = (
        Path(__file__).resolve().parents[2] / "src/nnos/hub/web/index.html"
    ).read_text(encoding="utf-8")
    assert 'referrerpolicy="no-referrer"' in html
    assert html.count('img.referrerPolicy = "no-referrer";') >= 3
