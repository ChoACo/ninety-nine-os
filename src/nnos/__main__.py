"""Command-line entry point for the Ninety-Nine OS HUD and Headless Mini-PC Hub."""

from __future__ import annotations

import sys


def _dispatch() -> int:
    if "--headless" in sys.argv[1:]:
        from nnos.hub.cli import main as hub_main

        filtered = [arg for arg in sys.argv[1:] if arg != "--headless"]
        return hub_main(filtered)

    from nnos.hud.app import main as hud_main

    return hud_main()


if __name__ == "__main__":
    raise SystemExit(_dispatch())
