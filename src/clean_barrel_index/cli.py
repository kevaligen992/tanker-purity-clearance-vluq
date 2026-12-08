from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Sequence

from clean_barrel_index.pipeline import CleanBarrelPipeline, resolve_project_root
from clean_barrel_index.tanker_epoch_vault.contracts import (
    EpochRollbackRequest,
    EpochSwitchRequest,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clean_barrel_index",
        description="Semiconductor ultrapure PFA drum and ISO tanker slot index CLI",
    )
    parser.add_argument("--db-path", default=None, help="Optional SQLite WAL path (or :memory:)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run full incremental index, leach revocation, and rollback demo")

    deg = sub.add_parser("degraded", help="Run dirty-input rejection and unwritable-path fallback demo")
    deg.add_argument("--blocker-path", default=None, help="Regular file path used as directory blocker")

    srch = sub.add_parser("search", help="Search available ultrapure PFA drum/ISO tanker fill berths")
    srch.add_argument("--grade", default="G5", help="Purity grade or alias (e.g. G5, SEMI-G4)")
    srch.add_argument("--chemical", default="EL_HF", help="Chemical service or alias (e.g. EL_HF, HF-49-EL)")
    srch.add_argument("--diss", default="DISS_632", help="DISS valve standard")
    srch.add_argument("--hub", default="", help="Optional berth hub filter")
    srch.add_argument("--tags", default="n2_blanket_ok,inline_icp_ms", help="Comma-separated telemetry tags")
    srch.add_argument("--window-start", default=None, help="UTC ISO-8601 start")
    srch.add_argument("--window-end", default=None, help="UTC ISO-8601 end")
    srch.add_argument("--strict-tier", action="store_true", help="Disallow higher purity downgrade matching")
    srch.add_argument("--top-k", type=int, default=10, help="Maximum candidates to return")

    ep = sub.add_parser("epoch", help="Inspect, switch, or rollback active tanker slot epoch")
    ep.add_argument("--action", choices=("status", "switch", "rollback"), default="status")
    ep.add_argument("--target-epoch", default="epoch-cli-002", help="Target epoch identifier")
    ep.add_argument("--expected-version", type=int, default=None, help="Expected optimistic lock version")
    ep.add_argument("--actor", default="cli-operator", help="Operator identifier")
    ep.add_argument("--reason", default="CLI_EPOCH_OPERATION", help="Audit reason")

    ev = sub.add_parser("eval", help="Run offline retrieval evaluation on mixed/empty/all-negative queries")
    ev.add_argument("--eval-file", default=None, help="Path to evaluation query JSON")
    ev.add_argument("--k", type=int, default=5, help="Cutoff k for NDCG@k and Recall@k")

    rcpt = sub.add_parser("receipt", help="Query tanker inbound cleanliness grading receipts")
    rcpt.add_argument("--slot-id", default=None, help="Slot id to fetch (original + partial recheck receipts)")
    rcpt.add_argument("--tanker-id", default=None, help="Filter latest receipts by tanker id")
    return parser


def dispatch_cli(argv: Sequence[str] | None = None) -> tuple[int, dict[str, object]]:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    db_path = args.db_path or ":memory:"
    pipe = CleanBarrelPipeline(db_path=db_path)
    try:
        if args.command == "demo":
            return 0, pipe.run_demo()

        if args.command == "degraded":
            blocker = Path(args.blocker_path) if args.blocker_path else None
            return 0, pipe.run_degraded_demo(blocker_path=blocker)

        if args.command == "search":
            tags = tuple(t.strip() for t in args.tags.split(",") if t.strip())
            res = pipe.search_and_score(
                grade=args.grade,
                chemical=args.chemical,
                diss_valve=args.diss,
                berth_hub=args.hub,
                tags=tags,
                window_start=args.window_start,
                window_end=args.window_end,
                strict_tier=bool(args.strict_tier),
                top_k=max(1, args.top_k),
            )
            return 0, res

        if args.command == "epoch":
            cur = pipe.vault.current_epoch()
            if args.action == "status":
                return 0, {"status": "OK", "epoch": cur.to_dict(), "ledger": pipe.ledger.summarize()}
            expected = cur.epoch_version if args.expected_version is None else args.expected_version
            if args.action == "switch":
                out = pipe.vault.advance_epoch(
                    EpochSwitchRequest(
                        target_epoch_id=args.target_epoch,
                        expected_version=expected,
                        actor=args.actor,
                        reason=args.reason,
                    )
                )
                return (0 if out.accepted else 2), out.to_dict()
            out = pipe.vault.rollback_epoch(
                EpochRollbackRequest(
                    target_epoch_id=args.target_epoch,
                    expected_version=expected,
                    actor=args.actor,
                    reason=args.reason,
                )
            )
            return (0 if out.accepted else 2), out.to_dict()

        if args.command == "receipt":
            return 0, pipe.list_slot_receipts(
                slot_id=args.slot_id,
                tanker_id=args.tanker_id,
            )

        if args.command == "eval":
            eval_path = Path(args.eval_file) if args.eval_file else (
                resolve_project_root() / "sample_data" / "berth_eval_queries_mixed.json"
            )
            doc = json.loads(eval_path.read_text(encoding="utf-8"))
            summary = pipe.evaluator.evaluate_suite(doc.get("queries", []), k=args.k)
            return 0, {"status": "EVAL_OK", "summary": summary.to_dict()}

        return 1, {"error": f"unknown command: {args.command}"}
    finally:
        pipe.close()


def main(argv: Sequence[str] | None = None) -> int:
    code, payload = dispatch_cli(argv)
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
