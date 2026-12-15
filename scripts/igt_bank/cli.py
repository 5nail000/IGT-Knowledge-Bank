"""Командная строка IGT-Knowledge-Bank."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from igt_bank.build import build_current
from igt_bank.check import check_bank
from igt_bank.enrich import enrich
from igt_bank.fetch import fetch_sources
from igt_bank.logging_setup import configure_logging, get_logger
from igt_bank.paths import project_root


def main(argv: list[str] | None = None, root: Path | None = None) -> int:
    configure_logging()
    logger = get_logger()
    parser = argparse.ArgumentParser(prog="igt")
    parser.add_argument("--root", type=Path, default=None)
    subparsers = parser.add_subparsers(dest="command", required=True)

    fetch_parser = subparsers.add_parser("fetch")
    fetch_parser.add_argument("--channel")
    fetch_parser.add_argument("--playlist")
    fetch_parser.add_argument("--force", action="store_true")
    fetch_parser.add_argument("--pause", type=float, default=3)

    enrich_parser = subparsers.add_parser("enrich")
    enrich_parser.add_argument("--url")
    enrich_parser.add_argument("--channel")
    enrich_parser.add_argument("--playlist")

    subparsers.add_parser("check")
    subparsers.add_parser("build")
    args = parser.parse_args(argv)
    base = (args.root or root or project_root()).resolve()
    logger.info("Проект: %s", base)
    logger.info("Команда: %s", args.command)

    if args.command == "fetch":
        report = fetch_sources(
            base,
            channel=args.channel,
            playlist=args.playlist,
            force=args.force,
            pause_seconds=args.pause,
        )
        return 1 if report.failed else 0
    if args.command == "enrich":
        return enrich(
            base,
            url=args.url,
            channel=args.channel,
            playlist=args.playlist,
        )
    if args.command == "check":
        return 1 if check_bank(base) else 0
    try:
        build_current(base)
    except RuntimeError:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
