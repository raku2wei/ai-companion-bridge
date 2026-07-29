"""ai-companion-bridge 起動エントリポイント。

使い方:
    cd core
    .venv/bin/python main.py [--config config.yaml]
"""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

import uvicorn

from core_bridge.config import load_config
from core_bridge.server import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="ai-companion-bridge")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).parent / "config.yaml",
        help="設定ファイルのパス(デフォルト: core/config.yaml)",
    )
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    config = load_config(args.config)
    app = create_app(config)
    uvicorn.run(app, host=config.server.host, port=config.server.port)


if __name__ == "__main__":
    main()
