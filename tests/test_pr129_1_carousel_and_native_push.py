"""PR-129.1 tests: Smooth carousel, lightbox swipe, and native RFC 8291/8292 Web Push."""

from __future__ import annotations

import base64
import json
import os
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from nnos.hub.auth_tokens import ROLE_ADMIN, AuthPrincipal
from nnos.hub.web_push import (
    HubWebPushManager,
    _b64url_decode,
    _b64url_encode,
    _build_vapid_auth_header,
    _encrypt_aes128gcm,
    _generate_vapid_keypair,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "src" / "nnos" / "hub" / "web"


def test_native_aes128gcm_roundtrip_and_vapid_es256_verify() -> None:
    # 1. Generate fake browser PushSubscription keys (P-256 + 16B auth)
    ua_priv = ec.generate_private_key(ec.SECP256R1())
    ua_pub_bytes = ua_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    auth_secret = os.urandom(16)
    plaintext_payload = json.dumps(
        {"title": "99 OS 테스트", "body": "잠금화면 푸시 정상"},
        ensure_ascii=False,
    ).encode("utf-8")

    # 2. Encrypt via native RFC 8291 encoder
    encrypted = _encrypt_aes128gcm(
        plaintext_payload,
        _b64url_encode(ua_pub_bytes),
        _b64url_encode(auth_secret),
    )

    # 3. Decrypt as a browser Push Service / User Agent per RFC 8291
    salt = encrypted[:16]
    (rs,) = struct.unpack("!I", encrypted[16:20])
    assert rs == 4096
    keyid_len = encrypted[20]
    assert keyid_len == 65
    as_pub_bytes = encrypted[21 : 21 + keyid_len]
    ciphertext = encrypted[21 + keyid_len :]

    as_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub_bytes)
    shared = ua_priv.exchange(ec.ECDH(), as_pub)
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes,
    ).derive(shared)
    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)
    decrypted = AESGCM(cek).decrypt(nonce, ciphertext, None)
    assert decrypted.endswith(b"\x02")
    assert decrypted[:-1] == plaintext_payload

    # 4. Verify RFC 8292 VAPID ES256 JWT signature
    pub_b64, priv_pem = _generate_vapid_keypair()
    auth_header = _build_vapid_auth_header(
        endpoint="https://fcm.googleapis.com/fcm/send/abc123",
        vapid_private_pem=priv_pem,
        vapid_public_key=pub_b64,
        subject="mailto:admin@ninety-nine-vintage.store",
    )
    assert auth_header.startswith("vapid t=")
    assert f", k={pub_b64}" in auth_header
    jwt_token = auth_header.split("t=")[1].split(",")[0]
    h_b64, c_b64, s_b64 = jwt_token.split(".")
    claims = json.loads(_b64url_decode(c_b64))
    assert claims["aud"] == "https://fcm.googleapis.com"
    assert claims["sub"] == "mailto:admin@ninety-nine-vintage.store"

    raw_sig = _b64url_decode(s_b64)
    assert len(raw_sig) == 64
    r = int.from_bytes(raw_sig[:32], "big")
    s = int.from_bytes(raw_sig[32:], "big")
    der_sig = encode_dss_signature(r, s)
    pub_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _b64url_decode(pub_b64))
    pub_key.verify(der_sig, f"{h_b64}.{c_b64}".encode("ascii"), ec.ECDSA(hashes.SHA256()))


def test_send_test_push_success_and_stale_cleanup(tmp_path: Path) -> None:
    mgr = HubWebPushManager(data_dir=tmp_path)
    principal = AuthPrincipal(
        token_id="master",
        role=ROLE_ADMIN,
        store_scope="all",
        allowed_stores=("ninety_nine", "damine"),
        label="관리자",
    )
    ua_priv = ec.generate_private_key(ec.SECP256R1())
    ua_pub = _b64url_encode(
        ua_priv.public_key().public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint,
        )
    )
    auth_b64 = base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode("ascii")
    ep = "https://fcm.googleapis.com/fcm/send/device-1"
    mgr.subscribe(principal, {"endpoint": ep, "keys": {"p256dh": ua_pub, "auth": auth_b64}})

    # HTTP 201 Created -> ok=True
    with patch("httpx.post", return_value=SimpleNamespace(status_code=201, text="")) as mock_post:
        res = mgr.send_test_push(principal)
        assert res["ok"] is True
        assert res["sent"] == 1
        assert mock_post.called

    # HTTP 410 Gone -> stale subscription removed + actionable Korean error
    with patch("httpx.post", return_value=SimpleNamespace(status_code=410, text="Gone")):
        res2 = mgr.send_test_push(principal)
        assert res2["ok"] is False
        assert res2["stale_removed"] == 1
        assert "만료된 푸시 구독" in res2["error"]
    assert mgr.get_preferences(principal)["subscription_count"] == 0


def test_pickup_smooth_carousel_and_lightbox_assets() -> None:
    pickup_js = (WEB_DIR / "pickup" / "app.js").read_text(encoding="utf-8")
    css = (WEB_DIR / "shared" / "layout.css").read_text(encoding="utf-8")
    lb_js = (WEB_DIR / "shared" / "lightbox.js").read_text(encoding="utf-8")
    sw_js = (WEB_DIR / "sw.js").read_text(encoding="utf-8")

    assert "carousel-track" in pickup_js
    assert "translate3d(calc(-33.333333%" in pickup_js
    assert "card-check-pop" in pickup_js
    assert ".carousel-track.is-animating" in css
    assert "lb-sliding" in lb_js
    assert "nnos-shell-v4" in sw_js
