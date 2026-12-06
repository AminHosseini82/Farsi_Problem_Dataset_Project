"""CLI entrypoint for V4 strictly separated two-phase dataset generation pipeline."""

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
from generation_pipeline.core.config import DEFAULT_BATCH_SIZE, DEFAULT_POOL_SIZE  # noqa: E402
from generation_pipeline.core.pool_manager import (  # noqa: E402
    extract_raw_pool,
    generate_pool_diff,
    lock_pool,
    topup_pool,
    validate_clean_microbatch,
)
from generation_pipeline.core.staging_engine import (  # noqa: E402
    check_phrase_limits,
    prepare_generation_batch,
    validate_gen_microbatch,
)


def build_parser() -> argparse.ArgumentParser:
    """Construct the CLI parser for Phase 1, Phase 2, and Phase 3 commands."""
    parser = argparse.ArgumentParser(
        prog="gen_tool",
        description="V4 Strictly Separated Two-Phase Dataset Generation Pipeline CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ext = sub.add_parser("extract-raw-pool", help="Phase 1: Extract raw candidate pool from Raw_Dataset")
    p_ext.add_argument("--pool-size", type=int, default=DEFAULT_POOL_SIZE)
    p_ext.add_argument("--force", action="store_true", help="Confirm even if an unconsumed pool exists")

    p_top = sub.add_parser("topup-pool", help="Phase 1: Extract replacement candidates for DROP deficit")
    p_top.add_argument("--pool-id", required=True)

    p_vc = sub.add_parser(
        "validate-clean-microbatch",
        help="Phase 1: Validate and checkpoint KEEP/EDITED/DROP academic cleansing micro-batch",
    )
    p_vc.add_argument("--pool-id", required=True)
    p_vc.add_argument("--input-file", type=Path, required=True)

    p_pd = sub.add_parser("pool-diff", help="Phase 1: Generate cleansing_diff.md with 50-sample inspection")
    p_pd.add_argument("--pool-id", required=True)
    p_pd.add_argument("--seed", type=int, default=42)

    p_lp = sub.add_parser("lock-pool", help="Phase 1 Gate: Lock validated clean pool as LOCKED_CLEAN")
    p_lp.add_argument("--pool-id", required=True)
    p_lp.add_argument("--approve", action="store_true", help="Explicit human approval")
    p_lp.add_argument(
        "--allow-partial-exhausted",
        action="store_true",
        help="Allow locking below 500 only when Raw_Dataset has no unseen candidates left",
    )

    p_pb = sub.add_parser("prepare-batch", help="Phase 2: Slice 100 sentences from LOCKED_CLEAN pool")
    p_pb.add_argument("--pool-id", required=True)
    p_pb.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)

    p_cpl = sub.add_parser("check-phrase-limits", help="Phase 2: Check (incorrect_phrase, correct_phrase) cap <= 20")
    p_cpl.add_argument("--batch-id", required=True)
    p_cpl.add_argument("--phrases-file", type=Path, required=True)

    p_vg = sub.add_parser(
        "validate-gen-microbatch",
        help="Phase 2: Validate and stage error-injected micro-batch into Staging/",
    )
    p_vg.add_argument("--batch-id", required=True)
    p_vg.add_argument("--input-file", type=Path, required=True)

    p_bd = sub.add_parser("batch-diff", help="Phase 3: Generate batch_YYY_diff.md for human review")
    p_bd.add_argument("--batch-id", required=True)

    p_cb = sub.add_parser("commit-batch", help="Phase 3: Atomically commit approved staging batch")
    p_cb.add_argument("--batch-id", required=True)
    p_cb.add_argument("--approve", action="store_true", help="Explicit human approval")

    sub.add_parser("status", help="Show current pools, batches, and Phase 1/2/3 pipeline status")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "extract-raw-pool":
        res = extract_raw_pool(pool_size=args.pool_size, force=args.force)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "topup-pool":
        res = topup_pool(pool_id=args.pool_id)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "validate-clean-microbatch":
        items = json.loads(args.input_file.read_text(encoding="utf-8"))
        res = validate_clean_microbatch(pool_id=args.pool_id, microbatch_items=items)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "pool-diff":
        res = generate_pool_diff(pool_id=args.pool_id, seed=args.seed)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "lock-pool":
        res = lock_pool(
            pool_id=args.pool_id,
            user_approved=args.approve,
            allow_partial_exhausted=args.allow_partial_exhausted,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "prepare-batch":
        res = prepare_generation_batch(pool_id=args.pool_id, batch_size=args.batch_size)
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

    if args.command == "batch-diff":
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
