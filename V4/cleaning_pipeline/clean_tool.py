"""CLI entrypoint for V4 dataset pre-audit, micro-batch validation, commit, and reconciliation."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cleaning_pipeline.core.auditor import audit_dataset, prepare_cleaning_batch
from cleaning_pipeline.core.committer import (
    commit_cleaned_batch,
    get_cleaning_status,
    reconcile_phrase_counts,
)
from cleaning_pipeline.core.config import AUDIT_REPORT_PATH, FINAL_DATASET_PATH
from cleaning_pipeline.core.repairer import validate_and_save_cleaned_microbatch


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clean_tool",
        description="V4 Dataset Audit, Cleansing & Reconciliation CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_audit = sub.add_parser("audit-dataset", help="Run read-only pre-audit on final_dataset_in_V4.json")
    p_audit.add_argument("--dataset", type=Path, default=FINAL_DATASET_PATH)
    p_audit.add_argument("--report", type=Path, default=AUDIT_REPORT_PATH)

    p_prep = sub.add_parser("prepare-batch", help="Prepare next macro-batch input JSON")
    p_prep.add_argument("--batch-size", type=int, default=100)
    p_prep.add_argument("--priority", choices=["flagged_first", "sequential"], default="flagged_first")

    p_val = sub.add_parser("validate-microbatch", help="Validate and checkpoint repaired micro-batch")
    p_val.add_argument("--batch-id", required=True)
    p_val.add_argument("--input-file", type=Path, required=True)

    p_com = sub.add_parser("commit-batch", help="Commit staged batch after human approval")
    p_com.add_argument("--batch-id", required=True)
    p_com.add_argument("--approve", action="store_true", help="Confirm human review and approval")

    p_rec = sub.add_parser("reconcile-counts", help="Rebuild old_data_error_phrase_counts.json")
    p_rec.add_argument("--no-old-data", action="store_true")
    p_rec.add_argument("--no-generated", action="store_true")

    sub.add_parser("status", help="Show current cleansing progress")
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "audit-dataset":
        report = audit_dataset(dataset_path=args.dataset, report_path=args.report)
        summary = {k: v for k, v in report.items() if k not in {"record_index", "flagged_records"}}
        summary["report_path"] = str(args.report)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.command == "prepare-batch":
        res = prepare_cleaning_batch(batch_size=args.batch_size, priority=args.priority)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "validate-microbatch":
        items = json.loads(args.input_file.read_text(encoding="utf-8"))
        res = validate_and_save_cleaned_microbatch(batch_id=args.batch_id, microbatch_items=items)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "commit-batch":
        res = commit_cleaned_batch(batch_id=args.batch_id, user_approved=args.approve)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "reconcile-counts":
        res = reconcile_phrase_counts(
            include_old_data=not args.no_old_data,
            include_generated=not args.no_generated,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if args.command == "status":
        res = get_cleaning_status()
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
