"""CLI launcher for the real GENESIS MED Live Workbench backend."""

from __future__ import annotations

import argparse

import uvicorn

from .server import create_live_app


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m genesis_med.live",
        description="Run the real GENESIS MED Live AI + gene upload API server.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18810)
    args = parser.parse_args()
    app = create_live_app()
    uvicorn.run(
        app, host=args.host, port=args.port, log_level="warning", timeout_graceful_shutdown=5
    )


if __name__ == "__main__":
    main()
