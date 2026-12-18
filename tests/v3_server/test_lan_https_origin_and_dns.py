"""Regression tests for LAN HTTPS origin unification, split-DNS, and legacy handoff."""

from __future__ import annotations

import shutil
import socket
import socketserver
import struct
import subprocess
import threading
from pathlib import Path

import pytest
from dnslib import QTYPE, RCODE, RR, A, DNSQuestion, DNSRecord
from fastapi.testclient import TestClient

from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig
from nnos.v3_server.lan_dns import (
    LanDnsService,
    LanSplitResolver,
    build_local_reply,
    normalize_name,
    parse_upstream,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_ROOT = REPO_ROOT / "src" / "nnos" / "hub" / "web"
DEPLOY_ROOT = REPO_ROOT / "deploy"
CANONICAL_ORIGIN = "https://os.ninety-nine-vintage.store"
LAN_HOST = "192.168.219.105"


def _settings(tmp_path: Path) -> ServerSettings:
    store_dir = tmp_path / "data"
    store_dir.mkdir(parents=True, exist_ok=True)
    return ServerSettings(
        env="test",
        dry_run=True,
        auth_token="test-admin-token",
        state_dir=tmp_path / "state",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "나인티나인", store_dir, False),
        },
    )


# ---------------------------------------------------------------------------
# Legacy HTTP direct-IP entry -> canonical HTTPS token handoff
# ---------------------------------------------------------------------------


def test_legacy_lan_host_html_routes_hand_off_to_canonical_https(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app, base_url=f"http://{LAN_HOST}:8799") as legacy_client:
        for path in ("/admin", "/admin/", "/pickup", "/pickup/", "/admin/index.html"):
            res = legacy_client.get(path)
            assert res.status_code == 200, path
            assert res.headers["content-type"].startswith("text/html")
            assert res.headers["cache-control"] == "no-store"
            assert CANONICAL_ORIGIN in res.text
            assert "#nnos_handoff=" in res.text
            assert "nnos_token_admin" in res.text
            assert "location.replace(target + hash)" in res.text

        # Non-HTML assets under the legacy host still load normally.
        js_res = legacy_client.get("/shared/api.js")
        assert js_res.status_code == 200
        assert "javascript" in js_res.headers["content-type"]
        assert "#nnos_handoff=" not in js_res.text

        admin_js = legacy_client.get("/admin/app.js")
        assert admin_js.status_code == 200
        assert "javascript" in admin_js.headers["content-type"]

        # Root remains stealth 404 even on the legacy host.
        root_res = legacy_client.get("/")
        assert root_res.status_code == 404
        assert "404 Not Found" in root_res.text

    with TestClient(app, base_url=CANONICAL_ORIGIN) as canonical_client:
        res = canonical_client.get("/admin")
        assert res.status_code == 200
        assert "text/html" in res.headers["content-type"]
        assert "#nnos_handoff=" not in res.text
        assert "app.js" in res.text

        pickup = canonical_client.get("/pickup")
        assert pickup.status_code == 200
        assert "#nnos_handoff=" not in pickup.text


def test_access_check_returns_canonical_origin_only() -> None:
    from types import SimpleNamespace

    from nnos.v3_server.routers.legacy_compat import compat_access_check

    request = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"x-forwarded-for": "192.168.219.104"},
    )
    data = compat_access_check(request)
    assert data["web_allowed"] is True
    assert data["prefer_lan"] is False
    assert data["lan_origin"] == ""
    assert data["canonical_origin"] == CANONICAL_ORIGIN
    assert data["cloud_origin"] == CANONICAL_ORIGIN


# ---------------------------------------------------------------------------
# Service Worker (browser Web Push) + frontend static checks
# ---------------------------------------------------------------------------


def test_sw_route_serves_notification_only_worker(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        res = client.get("/sw.js")
        assert res.status_code == 200
        assert res.headers["content-type"].startswith("application/javascript")
        assert res.headers["cache-control"] == "no-cache"
        text = res.text
        assert 'addEventListener("push"' in text
        assert 'addEventListener("notificationclick"' in text
        assert 'addEventListener("fetch"' not in text
        assert "caches.open" not in text
        assert ".unregister(" not in text
        assert "skipWaiting" in text


def test_frontend_uses_single_canonical_origin_and_browser_push_sw() -> None:
    pwa = (WEB_ROOT / "shared" / "pwa.js").read_text(encoding="utf-8")
    assert "미지원 브라우저" not in pwa
    assert 'register("/sw.js"' in pwa
    assert "swReg || (await navigator.serviceWorker.ready)" not in pwa
    assert "const browserPushSupported = Boolean(" in pwa
    assert "window.isSecureContext" in pwa

    access_gate = (WEB_ROOT / "shared" / "access_gate.js").read_text(encoding="utf-8")
    assert "http://192.168.219.105:8799" not in access_gate
    assert "prefer_lan" not in access_gate
    assert CANONICAL_ORIGIN in access_gate
    assert "buildOriginHandoffUrl(CLOUD_ORIGIN)" in access_gate
    assert "nnos_handoff=" in access_gate

    api_js = (WEB_ROOT / "shared" / "api.js").read_text(encoding="utf-8")
    assert "maybeSwitchToCloudFromLan" not in api_js
    assert "auto_qr" not in api_js

    qr_scanner = (WEB_ROOT / "shared" / "qr_scanner.js").read_text(encoding="utf-8")
    assert "auto_qr" not in qr_scanner
    assert CANONICAL_ORIGIN not in qr_scanner

    admin_app = (WEB_ROOT / "admin" / "app.js").read_text(encoding="utf-8")
    pickup_app = (WEB_ROOT / "pickup" / "app.js").read_text(encoding="utf-8")
    assert 'window.location.hostname === "os.ninety-nine-vintage.store"' not in admin_app
    assert 'window.location.hostname === "os.ninety-nine-vintage.store"' not in pickup_app


# ---------------------------------------------------------------------------
# Split-DNS resolver
# ---------------------------------------------------------------------------


class _FixedUpstreamHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        raw, sock = self.request
        query = DNSRecord.parse(raw)
        reply = query.reply()
        reply.add_answer(RR(query.q.qname, QTYPE.A, ttl=30, rdata=A("203.0.113.7")))
        sock.sendto(reply.pack(), self.client_address)


def _tcp_exchange(port: int, raw: bytes, timeout: float = 3.0) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(struct.pack("!H", len(raw)) + raw)
        length = struct.unpack("!H", sock.recv(2))[0]
        data = b""
        while len(data) < length:
            chunk = sock.recv(length - len(data))
            if not chunk:
                raise ConnectionError("unexpected EOF")
            data += chunk
        return data


def _answers(record: DNSRecord, rtype: int = 1) -> list[str]:
    return [str(rr.rdata) for rr in record.rr if int(rr.rtype) == rtype]


def test_parse_upstream_and_normalize_name() -> None:
    assert parse_upstream("1.1.1.1") == ("1.1.1.1", 53)
    assert parse_upstream("8.8.8.8:5353") == ("8.8.8.8", 5353)
    assert parse_upstream("[2001:4860:4860::8888]:53") == ("2001:4860:4860::8888", 53)
    assert normalize_name("OS.Ninety-Nine-Vintage.Store.") == "os.ninety-nine-vintage.store"
    with pytest.raises(ValueError):
        parse_upstream("")
    with pytest.raises(ValueError):
        parse_upstream("host:notaport")


def test_local_dns_reply_only_answers_exact_a() -> None:
    domain = "os.ninety-nine-vintage.store"
    query = DNSRecord.question(domain, "A")
    parsed = DNSRecord.parse(build_local_reply(query, LAN_HOST, ttl=60).pack())
    assert parsed.header.aa == 1
    assert parsed.header.ra == 1
    assert int(parsed.header.rcode) == int(RCODE.NOERROR)
    assert _answers(parsed) == [LAN_HOST]
    assert int(parsed.rr[0].ttl) == 60

    for qtype in (28, 64, 65, 5, 16, 255):  # AAAA, SVCB, HTTPS, CNAME, TXT, ANY
        q = DNSRecord(q=DNSQuestion(domain, qtype))
        reply = DNSRecord.parse(build_local_reply(q, LAN_HOST, ttl=60).pack())
        assert int(reply.header.rcode) == int(RCODE.NOERROR), qtype
        assert len(reply.rr) == 0, qtype


def test_resolver_local_answers_forwarding_and_servfail() -> None:
    domain = "os.ninety-nine-vintage.store"
    upstream = socketserver.ThreadingUDPServer(("127.0.0.1", 0), _FixedUpstreamHandler)
    upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    upstream_thread.start()
    try:
        resolver = LanSplitResolver(
            domains=[domain],
            lan_ip=LAN_HOST,
            upstreams=[("127.0.0.1", int(upstream.server_address[1]))],
            ttl=60,
            timeout=1.0,
        )

        local_raw = DNSRecord.question(domain, "A").pack()
        local_reply = DNSRecord.parse(resolver.handle_raw(local_raw))
        assert _answers(local_reply) == [LAN_HOST]

        local_v6 = DNSRecord(q=DNSQuestion(domain, 28))
        v6_reply = DNSRecord.parse(resolver.handle_raw(local_v6.pack()))
        assert int(v6_reply.header.rcode) == 0 and len(v6_reply.rr) == 0

        other_raw = DNSRecord.question("example.com", "A").pack()
        other_reply = DNSRecord.parse(resolver.handle_raw(other_raw))
        assert _answers(other_reply) == ["203.0.113.7"]

        # Unresponsive upstream => SERVFAIL (never leak local domain answers).
        silent_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        silent_sock.bind(("127.0.0.1", 0))
        silent_port = silent_sock.getsockname()[1]
        try:
            broken = LanSplitResolver(
                domains=[domain],
                lan_ip=LAN_HOST,
                upstreams=[("127.0.0.1", silent_port)],
                timeout=0.15,
            )
            fail_reply = DNSRecord.parse(broken.handle_raw(other_raw))
            assert int(fail_reply.header.rcode) == int(RCODE.SERVFAIL)
        finally:
            silent_sock.close()

        # Malformed packet yields None instead of crashing.
        assert resolver.handle_raw(b"\x00\x01") is None
    finally:
        upstream.shutdown()
        upstream.server_close()


def test_lan_dns_service_serves_udp_and_tcp() -> None:
    domain = "os.ninety-nine-vintage.store"
    upstream = socketserver.ThreadingUDPServer(("127.0.0.1", 0), _FixedUpstreamHandler)
    upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    upstream_thread.start()
    service = None
    try:
        resolver = LanSplitResolver(
            domains=[domain],
            lan_ip=LAN_HOST,
            upstreams=[("127.0.0.1", int(upstream.server_address[1]))],
            ttl=60,
            timeout=1.0,
        )
        service = LanDnsService(resolver, listen="127.0.0.1", port=0)
        service.start()
        port = service.port
        assert port > 0

        udp_reply = DNSRecord.parse(
            DNSRecord.question(domain, "A").send("127.0.0.1", port, timeout=3.0)
        )
        assert _answers(udp_reply) == [LAN_HOST]

        tcp_query = DNSRecord.question(domain, "A").pack()
        tcp_reply = DNSRecord.parse(_tcp_exchange(port, tcp_query))
        assert _answers(tcp_reply) == [LAN_HOST]

        udp_v6 = DNSRecord.parse(
            DNSRecord(q=DNSQuestion(domain, 28)).send("127.0.0.1", port, timeout=3.0)
        )
        assert int(udp_v6.header.rcode) == 0 and len(udp_v6.rr) == 0

        forwarded = DNSRecord.parse(
            DNSRecord.question("example.com", "A").send("127.0.0.1", port, timeout=3.0)
        )
        assert _answers(forwarded) == ["203.0.113.7"]
    finally:
        if service is not None:
            service.shutdown()
        upstream.shutdown()
        upstream.server_close()


# ---------------------------------------------------------------------------
# Deploy config + PowerShell 5.1 script safety
# ---------------------------------------------------------------------------


def test_caddyfile_lan_hardening_and_dns_challenge() -> None:
    text = (DEPLOY_ROOT / "Caddyfile.lan").read_text(encoding="utf-8")
    assert CANONICAL_ORIGIN in text
    assert "auto_https disable_redirects" in text
    assert "storage file_system" in text
    assert "C:/ProgramData/NNOS/caddy/data" in text
    assert "C:/ProgramData/NNOS/caddy/logs/caddy.log" in text
    assert "dns cloudflare {env.CF_DNS_API_TOKEN}" in text
    assert "resolvers 1.1.1.1 8.8.8.8" in text
    assert "reverse_proxy 127.0.0.1:8799" in text
    assert "flush_interval -1" in text
    assert "header_up -CF-Connecting-IP" in text
    assert "header_up -X-Real-IP" in text
    assert "header_up -X-Forwarded-For" in text
    assert "header_up X-Forwarded-For {remote_host}" in text
    assert "header_up X-Real-IP {remote_host}" in text
    assert "http://" not in text


def test_lan_install_scripts_are_ascii_and_parse_in_windows_powershell_51(tmp_path: Path) -> None:
    scripts = [
        DEPLOY_ROOT / "install_lan_https.ps1",
        DEPLOY_ROOT / "start_lan_caddy.ps1",
        DEPLOY_ROOT / "install_lan_dns.ps1",
        DEPLOY_ROOT / "start_lan_dns.ps1",
    ]
    for script in scripts:
        raw = script.read_bytes()
        assert raw, script
        assert all(b < 128 for b in raw), f"non-ASCII bytes in {script.name}"

    install_https = (DEPLOY_ROOT / "install_lan_https.ps1").read_text(encoding="ascii")
    install_dns = (DEPLOY_ROOT / "install_lan_dns.ps1").read_text(encoding="ascii")
    assert "github.com/caddy-dns/cloudflare" in install_https
    assert "Protect-TokenFile" in install_https
    assert "Protect-Directory" in install_https
    assert "Redact-Secret" in install_https
    assert "Write-Host $token" not in install_https
    assert "NinetyNineOS_LAN_HTTPS_443" in install_https
    assert "RemoteAddress @($LanCidr)" in install_https
    assert "192.168.219.0/24" in install_https
    assert "192.168.219.0/24" in install_dns
    assert "dnslib" in install_dns
    assert "DNSQuestion" in install_dns

    ps_exe = shutil.which("powershell")
    if not ps_exe:
        pytest.skip("Windows PowerShell 5.1 not available on this platform")

    checker = tmp_path / "parse_check.ps1"
    checker.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "$failed = $false\n"
        "foreach ($p in $args) {\n"
        "  $tokens = $null\n"
        "  $errors = $null\n"
        "  [void][System.Management.Automation.Language.Parser]::ParseFile("
        "$p, [ref]$tokens, [ref]$errors)\n"
        "  if ($errors -and $errors.Count -gt 0) {\n"
        "    foreach ($e in $errors) { Write-Output ('ERR ' + $p + ': ' + $e.Message) }\n"
        "    $failed = $true\n"
        "  }\n"
        "}\n"
        "if ($failed) { exit 1 }\n"
        "Write-Output 'PS51_PARSE_OK'\n",
        encoding="ascii",
    )
    result = subprocess.run(
        [
            ps_exe,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(checker),
            *[str(s) for s in scripts],
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "PS51_PARSE_OK" in result.stdout
