"""Allow running `python -m nnos.v3_server`."""

from __future__ import annotations

from nnos.v3_server.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
