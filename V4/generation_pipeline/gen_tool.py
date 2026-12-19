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
from generation_pipeline.core.clean_samples import (  # noqa: E402
    build_and_append_clean_microbatch,
    commit_clean_batch,
    finalize_clean_batch_summary,
    get_next_microbatch as get_next_clean_microbatch,
    prepare_clean_batch,
)
from generation_pipeline.core.config import (  # noqa: E402
    CLEAN_BATCH_SIZE,
    CLEAN_MICROBATCH_DEFAULT,
    DATASET_SUMMARY_PATH,
    DEFAULT_BATCH_SIZE,
    DEFAULT_MICROBATCH_SIZE,
    FINAL_DATASET_PATH,
)
from generation_pipeline.core.summary import generate_dataset_summary  # noqa: E402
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
    p_pb.add_argument(
        "--focus-subcategories",
        nargs="+",
        default=None,
        metavar="LABEL",
        help=(
            "Focused mode (prd5.1): exact three labels 'کاربرد واژهٔ هم‌آوا یا متشابه با معنای نادرست', "
            "'غلط املایی متداول', 'مغایرت با رسم‌الخط معیار'"
        ),
    )
    p_pb.add_argument(
        "--ratio-common",
        type=float,
        default=0.80,
        help="Focused mode target common_80 ratio (default 0.80)",
    )

    p_nm = sub.add_parser(
        "get-next-microbatch",
        help="Return only the next 10-20 unprocessed sentences for low-token error injection / resume",
    )
    p_nm.add_argument("--batch-id", required=True)
    p_nm.add_argument("--size", type=int, default=DEFAULT_MICROBATCH_SIZE)
    p_nm.add_argument("--microbatch-size", type=int, default=None, help="Alias for --size (prd5.1)")
    p_nm.add_argument(
        "--include-candidates",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Focused batches: include prefiltered candidate list per sentence (default on)",
    )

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

    p_gs = sub.add_parser(
        "generate-summary",
        help="Regenerate V4/dataset_final/dataset_summary.json from the final dataset (zero tokens)",
    )
    p_gs.add_argument("--input", type=Path, default=FINAL_DATASET_PATH)
    p_gs.add_argument("--output", type=Path, default=DATASET_SUMMARY_PATH)

    p_pcb = sub.add_parser(
        "prepare-clean-batch",
        help="Slice unconsumed clean sentences from Clean_Gemini_Sentenses into a clean_samples batch (default 200)",
    )
    p_pcb.add_argument("--batch-size", type=int, default=CLEAN_BATCH_SIZE)
    p_pcb.add_argument("--target-clean-count", type=int, default=None)

    p_gcm = sub.add_parser(
        "get-next-clean-microbatch",
        help="Return only the next 25-40 unprocessed clean sentences as (sentence_id, text) pairs",
    )
    p_gcm.add_argument("--batch-id", required=True)
    p_gcm.add_argument("--microbatch-size", type=int, default=CLEAN_MICROBATCH_DEFAULT)

    p_bcm = sub.add_parser(
        "build-clean-microbatch",
        help="Validate compact clean audit decisions, build 5-key clean records, and checkpoint into Staging/",
    )
    p_bcm.add_argument("--batch-id", required=True)
    p_bcm.add_argument("--input-file", type=Path, required=True)

    p_fcs = sub.add_parser(
        "finalize-clean-summary",
        help="Generate batch_YYY_review_summary.md for a clean_samples batch",
    )
    p_fcs.add_argument("--batch-id", required=True)

    p_ccb = sub.add_parser(
        "commit-clean-batch",
        help="Atomically append an approved clean_samples batch (leaves old_data_error_phrase_counts.json untouched)",
    )
    p_ccb.add_argument("--batch-id", required=True)
    p_ccb.add_argument("--approve", action="store_true", help="Explicit human approval")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "prepare-batch":
        focus = None
        if args.focus_subcategories is not None:
            focus = [
                part.strip()
                for raw in args.focus_subcategories
                for part in raw.split(",")
                if part.strip()
            ]
        res = prepare_generation_batch(
            pool_id=args.pool_id,
            batch_size=args.batch_size,
            focus_subcategories=focus,
            ratio_common=args.ratio_common,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "get-next-microbatch":
        size = args.microbatch_size if args.microbatch_size is not None else args.size
        res = get_next_microbatch(
            batch_id=args.batch_id,
            size=size,
            include_candidates=args.include_candidates,
        )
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

    if args.command == "generate-summary":
        res = generate_dataset_summary(dataset_path=args.input, output_path=args.output)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "prepare-clean-batch":
        res = prepare_clean_batch(
            batch_size=args.batch_size,
            target_clean_count=args.target_clean_count,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "get-next-clean-microbatch":
        res = get_next_clean_microbatch(
            batch_id=args.batch_id,
            microbatch_size=args.microbatch_size,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "build-clean-microbatch":
        decisions = json.loads(args.input_file.read_text(encoding="utf-8"))
        res = build_and_append_clean_microbatch(batch_id=args.batch_id, decisions=decisions)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "finalize-clean-summary":
        res = finalize_clean_batch_summary(batch_id=args.batch_id)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "commit-clean-batch":
        res = commit_clean_batch(batch_id=args.batch_id, user_approved=args.approve)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
