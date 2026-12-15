"""Standalone CLI for generating V4 dataset_summary.json (zero AI tokens)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from generation_pipeline.core.config import DATASET_SUMMARY_PATH, FINAL_DATASET_PATH  # noqa: E402
from generation_pipeline.core.summary import generate_dataset_summary  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="generate_dataset_summary",
        description="Generate a compact JSON summary of final_dataset_in_V4.json (read-only).",
    )
    parser.add_argument("--input", type=Path, default=FINAL_DATASET_PATH, help="Input dataset JSON path")
    parser.add_argument("--output", type=Path, default=DATASET_SUMMARY_PATH, help="Output summary JSON path")
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")

    args = build_parser().parse_args(argv)
    try:
        summary = generate_dataset_summary(dataset_path=args.input, output_path=args.output)
    except (FileNotFoundError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    overview = summary["overview"]
    print(f"Summary written to: {args.output}")
    print(f"Total sentences: {overview['total_sentences']}")
    print(f"Total errors: {overview['total_errors']}")
    if overview["total_sentences"] == 0:
        print("Note: dataset currently has no records.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
