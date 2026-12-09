"""Spot64Bot command line."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from .config import Config, secret
from .proxy import Client, run_proxy
from .queue import Queue
from .service import serve


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("SPOT64_BOT_CONFIG", "~/.config/spot64/bot.toml")).expanduser(),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("serve", "proxy", "status"):
        commands.add_parser(name)
    commands.add_parser("replay").add_argument("delivery")
    args = parser.parse_args()
    os.umask(0o077)
    config = Config.load(args.config)
    if args.command == "serve":
        github_credentials = (
            "SPOT64_BOT_KEY_PATH",
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GH_ENTERPRISE_TOKEN",
            "GITHUB_ENTERPRISE_TOKEN",
            "GITHUB_APP_PRIVATE_KEY",
        )
        if any(os.environ.get(name) for name in github_credentials):
            parser.error("serve must not receive GitHub credentials or the App key path")
        serve(config, secret("SPOT64_BOT_WEBHOOK_SECRET"), secret("SPOT64_BOT_PROXY_SECRET"))
    elif args.command == "proxy":
        run_proxy(
            config,
            secret("SPOT64_BOT_PROXY_SECRET"),
            Path(secret("SPOT64_BOT_KEY_PATH")).expanduser(),
        )
    elif args.command == "status":
        status = Queue(config.state / "queue.sqlite3").status()
        try:
            status["audit_tail"] = Client(
                config.proxy_port, secret("SPOT64_BOT_PROXY_SECRET")
            ).call("audit_tail", "spot64-chess/.github")
        except (OSError, RuntimeError):
            status["audit_tail"] = "proxy unavailable; inspect its local audit database"
        print(json.dumps(status, indent=2))
    elif not Queue(config.state / "queue.sqlite3").replay(args.delivery, config.repositories):
        parser.error("delivery not found")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
