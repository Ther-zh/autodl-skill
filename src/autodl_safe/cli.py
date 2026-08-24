"""autodl_safe.cli — command-line entry point (autodl-safe / adl).

Built incrementally; the legacy `scripts/autodl_manager.py` remains the
compatibility entry point until migration completes, then becomes a thin
wrapper over this package.
"""

from __future__ import annotations

import argparse
import sys

from autodl_safe import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autodl-safe",
        description="AutoDL instance lifecycle manager (leases, jobs, idle reaper, 72h failsafe).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())