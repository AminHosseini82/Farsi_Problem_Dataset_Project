"""CLI entrypoint for V4 dataset generation pipeline."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from generation_pipeline.core.committer import (  # noqa: E402
    commit_generation_batch,
    generate_batch_diff,
    get_pipeline_status,
)
from generation_pipeline.core.config import DEFAULT_BATCH_SIZE, DEFAULT_MICROBATCH_SIZE  # noqa: E402
from generation_pipeline.core.staging_engine import (  # noqa: E402
    check_phrase_limits,
    get_next_microbatch,
    prepare_generation_batch,
    validate_gen_microbatch,
)


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI parser for generation, review, and commit commands."""
    parser = argparse.ArgumentParser(
        prog="gen_tool",
        description="V4 Dataset Generation Pipeline CLI (Pre-cleaned 200-sentence batches)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_pb = sub.add_parser(
        "prepare-batch",
        help="Slice unconsumed sentences from Clean_Gemini_Sentenses (default 200) or a legacy LOCKED_CLEAN pool",
    )
    p_pb.add_argument("--pool-id", default=None, help="Optional legacy LOCKED_CLEAN pool id")
    p_pb.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)

    p_nm = sub.add_parser(
        "get-next-microbatch",
        help="Return only the next 10-20 unprocessed sentences for low-token error injection / resume",
    )
    p_nm.add_argument("--batch-id", required=True)
    p_nm.add_argument("--size", type=int, default=DEFAULT_MICROBATCH_SIZE)

    p_cpl = sub.add_parser("check-phrase-limits", help="Check (incorrect_phrase, correct_phrase) cap <= 20")
    p_cpl.add_argument("--batch-id", required=True)
    p_cpl.add_argument("--phrases-file", type=Path, required=True)

    p_vg = sub.add_parser(
        "validate-gen-microbatch",
        help="Validate and stage error-injected micro-batch into Staging/ (supports INJECT/DEFER/FLAGGED_DIRTY_SOURCE)",
    )
    p_vg.add_argument("--batch-id", required=True)
    p_vg.add_argument("--input-file", type=Path, required=True)

    p_bd = sub.add_parser("batch-diff", help="Generate batch_YYY_diff.md and batch_YYY_review_summary.md")
    p_bd.add_argument("--batch-id", required=True)

    p_fs = sub.add_parser("finalize-summary", help="Generate batch_YYY_review_summary.md for human review")
    p_fs.add_argument("--batch-id", required=True)

    p_cb = sub.add_parser("commit-batch", help="Atomically commit approved staging batch")
    p_cb.add_argument("--batch-id", required=True)
    p_cb.add_argument("--approve", action="store_true", help="Explicit human approval")

    sub.add_parser("status", help="Show current clean source state, pools, batches, and pipeline status")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "prepare-batch":
        res = prepare_generation_batch(pool_id=args.pool_id, batch_size=args.batch_size)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "get-next-microbatch":
        res = get_next_microbatch(batch_id=args.batch_id, size=args.size)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "check-phrase-limits":
        phrases = json.loads(args.phrases_file.read_text(encoding="utf-8"))
        res = check_phrase_limits(batch_id=args.batch_id, phrases=phrases)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "validate-gen-microbatch":
        items = json.loads(args.input_file.read_text(encoding="utf-8"))
        res = validate_gen_microbatch(batch_id=args.batch_id, microbatch_items=items)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command in {"batch-diff", "finalize-summary"}:
        res = generate_batch_diff(batch_id=args.batch_id)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "commit-batch":
        res = commit_generation_batch(batch_id=args.batch_id, user_approved=args.approve)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "status":
        res = get_pipeline_status()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
