"""Thin argparse CLI wrapper for data_layer (build-base, build-custom, check-feature)."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import NoReturn

from data_layer.build import run_build_base, run_build_custom
from data_layer.config import redact
from data_layer.gates import check_feature


class _RedactingArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that redacts stderr messages without mutating global sys.stderr."""

    _par_url: str = ""

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if message:
            sys.stderr.write(redact(message, self._par_url))
            sys.stderr.flush()
        raise SystemExit(status)

    def error(self, message: str) -> NoReturn:
        self.exit(2, f"{self.prog}: error: {message}\n")


def _build_parser() -> _RedactingArgumentParser:
    parser = _RedactingArgumentParser(prog="python -m data_layer.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "build-base",
        help="Validate raw 1m data, rebuild default_*.parquet, chain custom layer, and update views/catalog.",
    )
    sub.add_parser(
        "build-custom",
        help="Recompute custom_*.parquet from default_*.parquet without touching raw or default layers.",
    )
    cf = sub.add_parser(
        "check-feature",
        help="Validate strategy_search/_drafts/<name>.{md,py} through Gates 1-4 and move to custom_features/.",
    )
    cf.add_argument("feature_name", help="Custom feature name (stem of _drafts/<name>.{md,py}).")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "build-base":
        result, exit_code = run_build_base()
        sys.stdout.write(json.dumps(result.to_dict(), allow_nan=False, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return exit_code
    if args.command == "build-custom":
        result, exit_code = run_build_custom()
        sys.stdout.write(json.dumps(result.to_dict(), allow_nan=False, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return exit_code
    if args.command == "check-feature":
        cf_result, exit_code = check_feature(args.feature_name)
        sys.stdout.write(json.dumps(cf_result.to_dict(), allow_nan=False, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return exit_code
    parser.error(f"unknown command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
