"""CLI for Main PC -> Server PC v3 operations and health checks."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from nnos.v3_client.api_client import ServerApiClient
from nnos.v3_client.config import ClientSettings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ninety-Nine OS v3 Main PC Client")
    parser.add_argument("--env-file", default=".env.client", help="Client .env file path")
    parser.add_argument("--server-url", default=None, help="Override server URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="Check Server PC health and store DB metrics")
    sub.add_parser("lockout", help="Check Damine 21:00 lockout countdown")

    p_skus = sub.add_parser("skus", help="List SKUs from Server PC single ledger")
    p_skus.add_argument("--store", default="ninety_nine", choices=["ninety_nine", "damine"])
    p_skus.add_argument("--q", default="")
    p_skus.add_argument("--limit", type=int, default=10)

    p_job = sub.add_parser("job", help="Enqueue a serialized CDP job on Server PC")
    p_job.add_argument("--store", required=True, choices=["ninety_nine", "damine"])
    p_job.add_argument("--type", required=True, dest="job_type")

    args = parser.parse_args(argv)
    base_settings = ClientSettings.from_env(Path(args.env_file))
    settings = (
        ClientSettings(
            server_url=args.server_url.rstrip("/"),
            admin_token=base_settings.admin_token,
            timeout_sec=base_settings.timeout_sec,
        )
        if args.server_url
        else base_settings
    )

    with ServerApiClient(settings) as client:
        if args.cmd == "status":
            out = {"health": client.health(), "stores": client.list_stores()["stores"]}
        elif args.cmd == "lockout":
            out = client.damine_lockout()
        elif args.cmd == "skus":
            out = client.list_skus(args.store, q=args.q, limit=args.limit)
        elif args.cmd == "job":
            out = client.enqueue_job(store_id=args.store, job_type=args.job_type)
        else:
            raise SystemExit(2)

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())