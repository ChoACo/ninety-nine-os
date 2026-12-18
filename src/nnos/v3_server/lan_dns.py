"""LAN split-DNS forwarder for the canonical Ninety-Nine OS HTTPS hostname.

Only the configured hostname is resolved locally (A -> server LAN IP).
AAAA/HTTPS/SVCB and other record types for that hostname return NODATA so browsers
cannot bypass the LAN path via public Cloudflare IPv6/hint records. All other
hostnames are forwarded verbatim to upstream resolvers (UDP with TCP fallback on TC).
"""

from __future__ import annotations

import argparse
import logging
import signal
import socket
import socketserver
import struct
import sys
import threading
from collections.abc import Sequence
from pathlib import Path

from dnslib import QTYPE, RCODE, RR, A, DNSRecord

LOG = logging.getLogger("nnos.lan_dns")

DEFAULT_DOMAIN = "os.ninety-nine-vintage.store"
DEFAULT_LAN_IP = "192.168.219.105"
DEFAULT_UPSTREAMS = ("1.1.1.1:53", "8.8.8.8:53")


def normalize_name(name: str) -> str:
    return str(name or "").strip().rstrip(".").lower()


def parse_upstream(spec: str) -> tuple[str, int]:
    raw = str(spec or "").strip()
    if not raw:
        raise ValueError("empty upstream")
    if raw.startswith("["):
        host, _, rest = raw[1:].partition("]")
        port = int(rest[1:]) if rest.startswith(":") else 53
    elif raw.count(":") == 1:
        host, port_text = raw.rsplit(":", 1)
        port = int(port_text)
    else:
        host, port = raw, 53
    host = host.strip()
    if not host or not (1 <= port <= 65535):
        raise ValueError(f"invalid upstream: {spec!r}")
    return host, port


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise ConnectionError("unexpected EOF")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _forward_tcp(raw: bytes, host: str, port: int, timeout: float) -> bytes:
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(struct.pack("!H", len(raw)) + raw)
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
        return _recv_exact(sock, length)


def forward_query(
    raw: bytes,
    upstreams: Sequence[tuple[str, int]],
    timeout: float = 2.0,
) -> bytes | None:
    for host, port in upstreams:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as sock:
                sock.settimeout(timeout)
                sock.sendto(raw, (host, port))
                data, _ = sock.recvfrom(65535)
            if len(data) >= 4 and (data[2] & 0x02):
                tcp_data = _forward_tcp(raw, host, port, timeout)
                if tcp_data:
                    return tcp_data
            return data
        except (OSError, ValueError, ConnectionError) as exc:
            LOG.debug("upstream %s:%s failed: %s", host, port, exc)
            continue
    return None


def build_local_reply(query: DNSRecord, lan_ip: str, ttl: int = 60) -> DNSRecord:
    reply = query.reply()
    reply.header.aa = 1
    reply.header.ra = 1
    q = query.q
    if q is not None and int(q.qclass) == 1 and int(q.qtype) == int(QTYPE.A):
        reply.add_answer(RR(q.qname, QTYPE.A, ttl=int(ttl), rdata=A(lan_ip)))
    return reply


def build_servfail(query: DNSRecord) -> DNSRecord:
    reply = query.reply()
    reply.header.rcode = int(RCODE.SERVFAIL)
    reply.header.ra = 1
    return reply


class LanSplitResolver:
    def __init__(
        self,
        *,
        domains: Sequence[str],
        lan_ip: str,
        upstreams: Sequence[tuple[str, int]],
        ttl: int = 60,
        timeout: float = 2.0,
    ) -> None:
        self.domains = frozenset(normalize_name(d) for d in domains if normalize_name(d))
        if not self.domains:
            raise ValueError("at least one local domain is required")
        self.lan_ip = str(lan_ip).strip()
        if not self.lan_ip:
            raise ValueError("lan_ip is required")
        self.upstreams = tuple(upstreams)
        if not self.upstreams:
            raise ValueError("at least one upstream resolver is required")
        self.ttl = int(ttl)
        self.timeout = float(timeout)

    def matches(self, qname: object) -> bool:
        return normalize_name(str(qname)) in self.domains

    def handle_raw(self, raw: bytes) -> bytes | None:
        try:
            query = DNSRecord.parse(raw)
        except Exception:
            return None
        q = query.q
        if q is None:
            return None
        try:
            if self.matches(q.qname) and int(q.qclass) == 1:
                return build_local_reply(query, self.lan_ip, self.ttl).pack()
        except Exception:
            LOG.exception("failed to build local DNS reply")
            return build_servfail(query).pack()

        forwarded = forward_query(raw, self.upstreams, self.timeout)
        if forwarded is not None:
            return forwarded
        try:
            return build_servfail(query).pack()
        except Exception:
            LOG.exception("failed to build SERVFAIL reply")
            return None


class _UDPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        raw, sock = self.request
        try:
            reply = self.server.resolver.handle_raw(raw)  # type: ignore[attr-defined]
            if reply:
                sock.sendto(reply, self.client_address)
        except Exception:
            LOG.exception("UDP DNS handler error")


class _TCPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        conn = self.request
        try:
            conn.settimeout(5.0)
            length = struct.unpack("!H", _recv_exact(conn, 2))[0]
            if length <= 0:
                return
            raw = _recv_exact(conn, length)
            reply = self.server.resolver.handle_raw(raw)  # type: ignore[attr-defined]
            if reply:
                conn.sendall(struct.pack("!H", len(reply)) + reply)
        except (OSError, ConnectionError):
            return
        except Exception:
            LOG.exception("TCP DNS handler error")


class _ThreadingUDPServer(socketserver.ThreadingUDPServer):
    allow_reuse_address = True
    daemon_threads = True


class _ThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class LanDnsService:
    def __init__(self, resolver: LanSplitResolver, listen: str = "0.0.0.0", port: int = 53) -> None:
        self.resolver = resolver
        self.listen = listen
        self.port = int(port)
        self._stop = threading.Event()
        self._udp = _ThreadingUDPServer((listen, self.port), _UDPHandler)
        bound_port = int(self._udp.server_address[1])
        try:
            self._tcp = _ThreadingTCPServer((listen, bound_port), _TCPHandler)
        except Exception:
            self._udp.server_close()
            raise
        self.port = bound_port
        self._udp.resolver = resolver  # type: ignore[attr-defined]
        self._tcp.resolver = resolver  # type: ignore[attr-defined]
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        for srv, label in ((self._udp, "udp"), (self._tcp, "tcp")):
            thread = threading.Thread(
                target=srv.serve_forever,
                name=f"lan-dns-{label}",
                daemon=True,
            )
            thread.start()
            self._threads.append(thread)
        LOG.info(
            "LAN DNS listening on %s:%s domains=%s lan_ip=%s upstreams=%s",
            self.listen,
            self.port,
            sorted(self.resolver.domains),
            self.resolver.lan_ip,
            self.resolver.upstreams,
        )

    def serve_forever(self) -> None:
        self.start()
        try:
            self._stop.wait()
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()

    def shutdown(self) -> None:
        self._stop.set()
        for srv in (self._udp, self._tcp):
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Ninety-Nine OS LAN split-DNS forwarder")
    parser.add_argument("--listen", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=53)
    parser.add_argument("--domain", action="append", dest="domains", default=None)
    parser.add_argument("--lan-ip", default=DEFAULT_LAN_IP)
    parser.add_argument("--upstream", action="append", dest="upstreams", default=None)
    parser.add_argument("--ttl", type=int, default=60)
    parser.add_argument("--timeout", type=float, default=2.0)
    parser.add_argument("--log-file", default="")
    return parser


def _configure_logging(log_file: str) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(path, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )


def _load_upstreams(values: Sequence[str] | None) -> list[tuple[str, int]]:
    specs: list[str] = []
    for value in values or list(DEFAULT_UPSTREAMS):
        specs.extend(part.strip() for part in str(value).split(",") if part.strip())
    if not specs:
        specs = list(DEFAULT_UPSTREAMS)
    return [parse_upstream(spec) for spec in specs]


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    _configure_logging(args.log_file)
    domains = args.domains or [DEFAULT_DOMAIN]
    try:
        upstreams = _load_upstreams(args.upstreams)
        resolver = LanSplitResolver(
            domains=domains,
            lan_ip=args.lan_ip,
            upstreams=upstreams,
            ttl=args.ttl,
            timeout=args.timeout,
        )
        service = LanDnsService(resolver, listen=args.listen, port=args.port)
    except Exception as exc:
        LOG.error("failed to start LAN DNS: %s", exc)
        return 1

    def _stop_handler(signum: int, _frame: object) -> None:
        LOG.info("received signal %s, stopping", signum)
        service._stop.set()  # noqa: SLF001

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop_handler)
        except (ValueError, OSError):
            pass

    service.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
