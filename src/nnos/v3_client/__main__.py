"""Allow running `python -m nnos.v3_client`."""

from __future__ import annotations

from nnos.v3_client.cli import main

if __name__ == "__main__":
    raise SystemExit(main())