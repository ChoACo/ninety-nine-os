"""CLI entrypoint for launching Ninety-Nine OS v3 FastAPI Server via Uvicorn."""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ninety-Nine OS v3 Server")
    parser.add_argument("--env-file", default=".env.staging", help="Path to .env file")
    parser.add_argument("--host", default=None, help="Bind host override")
    parser.add_argument("--port", type=int, default=None, help="Bind port override")
    args = parser.parse_args(argv)

    settings = ServerSettings.from_env(Path(args.env_file))
    host = args.host or settings.host
    port = args.port or settings.port

    app = create_app(settings)
    uvicorn.run(app, host=host, port=port, log_level="warning", access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
