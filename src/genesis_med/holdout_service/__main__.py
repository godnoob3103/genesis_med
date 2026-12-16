import argparse
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from .app import create_app
from .models import ServiceConfig


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="python -m genesis_med.holdout_service",
        description="Run the isolated holdout validation service.",
    )
    parser.add_argument("config", type=Path, help="Path to ServiceConfig JSON")
    parser.add_argument("port", nargs="?", type=int, default=8766, help="TCP port (default: 8766)")
    args = parser.parse_args(argv)
    config = ServiceConfig.model_validate_json(args.config.read_bytes())
    uvicorn.run(create_app(config), host="127.0.0.1", port=args.port,
                timeout_graceful_shutdown=5, log_level="warning")


if __name__ == "__main__":
    main()
