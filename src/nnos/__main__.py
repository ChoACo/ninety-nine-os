"""Ninety-Nine OS v3 entrypoint (Server-First, Zero-Qt)."""

from __future__ import annotations

import sys


def main() -> int:
    from nnos.hub.cli import main as hub_main

    return int(hub_main(sys.argv[1:]) or 0)


if __name__ == "__main__":
    raise SystemExit(main())