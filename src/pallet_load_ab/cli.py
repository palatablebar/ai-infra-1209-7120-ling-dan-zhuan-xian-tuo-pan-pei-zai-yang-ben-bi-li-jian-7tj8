"""Command-line interface supporting demo, degraded, assign, breaker, and eval."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from pallet_load_ab.ab_coordinator import PalletLoadABCoordinator, _project_root
from pallet_load_ab.pallet_wal_db import StaleConfigVersionError
from pallet_load_ab.stack_ortho_matrix.service import StackOrthoMatrixService


def _load_json(path: str | Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def run_demo(db_path: str | None = None) -> dict[str, Any]:
    """Run clean end-to-end LTL pallet A/B routing, guardrail, publish, and ledger verification."""
    root = _project_root()
    with tempfile.TemporaryDirectory() as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "demo_pallet_ab.sqlite3")
        coord = PalletLoadABCoordinator(db_path=resolved_db)
        requests_doc = _load_json(root / "sample_data" / "pallet_ab_requests.json")
        oos_doc = _load_json(root / "sample_data" / "pallet_oos_cases.json")

        assign_res = coord.assign_requests(requests_doc)
        guard_res = coord.evaluate_guardrail(
            {
                "srm_observation": {
                    "expected_bps": {"control_heuristic": 5000, "treat_3d_pack_milp": 3000, "treat_layer_dp_v2": 2000},
                    "observed_counts": {"control_heuristic": 5012, "treat_3d_pack_milp": 2995, "treat_layer_dp_v2": 1993},
                },
                "claim_series": [0.011, 0.012, 0.010, 0.011, 0.012],
                "observed_crush_rate": 0.013,
            }
        )
        uplift_res = coord.evaluate_uplift(
            {
                "buckets": {
                    "control": oos_doc["bucket_eval_cases"]["control"],
                    "treatment_uplift": oos_doc["bucket_eval_cases"]["treatment_uplift"],
                },
                "requests": requests_doc["requests"],
                "ood_probe_requests": oos_doc["ood_probe_requests"],
            }
        )

        state_before = coord.get_state()
        updated_layers = json.loads(json.dumps(state_before["layers"]))
        updated_layers[0]["experiments"][0]["variants"] = [
            {"variant_id": "control_heuristic", "weight": 0.40},
            {"variant_id": "treat_3d_pack_milp", "weight": 0.35},
            {"variant_id": "treat_layer_dp_v2", "weight": 0.25},
        ]
        pub_receipt = coord.publish_config(
            {
                "expected_version": state_before["version"],
                "layers": updated_layers,
                "reason": "demo-traffic-ramp-v2",
            }
        )
        export_file = Path(tmpdir) / "ledger_demo_export.json"
        ledger_res = coord.get_ledger_chain(export_path=export_file)
        return {
            "mode": "demo",
            "assigned_count": assign_res["count"],
            "srm_status": guard_res["srm"]["status"],
            "breaker_state": guard_res["breaker_decision"]["next_state"],
            "uplift_decision": uplift_res["uplift_report"]["comparisons"]["treatment_uplift"]["decision"],
            "offline_probe_passed": uplift_res["offline_probe"]["all_passed"],
            "published_version": pub_receipt["version"],
            "invalidated_modules": pub_receipt["invalidated_modules"],
            "ledger_chain_valid": ledger_res["summary"]["chain_valid"],
            "ledger_entries": ledger_res["summary"]["total_entries"],
        }


def run_degraded(db_path: str | None = None) -> dict[str, Any]:
    """Run dirty/degraded scenario exercising overlap conflict, SRM, OOD, breaker trip, and rollback."""
    root = _project_root()
    with tempfile.TemporaryDirectory() as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "degraded_pallet_ab.sqlite3")
        coord = PalletLoadABCoordinator(db_path=resolved_db)
        dirty_doc = _load_json(root / "sample_data" / "claim_guardrail_dirty.json")
        oos_doc = _load_json(root / "sample_data" / "pallet_oos_cases.json")

        matrix = StackOrthoMatrixService()
        conflict_layers = [
            {
                "layer_id": "layer_stack_algo",
                "layer_salt": "salt_conflict",
                "mutex_domain": "mutex_heavy_cargo_zone",
                "experiments": dirty_doc["conflicting_experiments"],
            }
        ]
        compiled_fwd, overlaps = matrix.compile_layers(conflict_layers, "hash-fwd", reject_overlaps=False)
        compiled_rev, _ = matrix.compile_layers(
            [
                {
                    "layer_id": "layer_stack_algo",
                    "layer_salt": "salt_conflict",
                    "mutex_domain": "mutex_heavy_cargo_zone",
                    "experiments": list(reversed(dirty_doc["conflicting_experiments"])),
                }
            ],
            "hash-rev",
            reject_overlaps=False,
        )
        from pallet_load_ab.pallet_req_router.service import normalize_utc_timestamp

        ts = normalize_utc_timestamp("2026-06-15T14:00:00Z")
        w_fwd, c_fwd, _ = matrix.arbitrate_for_timestamp(compiled_fwd, "hash-fwd", ts)
        w_rev, c_rev, _ = matrix.arbitrate_for_timestamp(compiled_rev, "hash-rev", ts)
        order_invariant = (
            w_fwd["layer_stack_algo"].exp_id == w_rev["layer_stack_algo"].exp_id
            and len(c_fwd) == len(c_rev)
        )

        # Welford large constant offset + zero variance check
        offset_stats = coord.srm_monitor.summarize_series(
            dirty_doc["claim_series_offset_stress"], metric_name="offset_claim"
        )
        zero_var_stats = coord.srm_monitor.summarize_series(
            dirty_doc["constant_zero_var_series"], metric_name="const_claim"
        )

        # Evaluate guardrail + auto_trip
        guard_res = coord.evaluate_guardrail(
            {
                "srm_observation": dirty_doc["srm_observation"],
                "claim_series": dirty_doc["claim_series_offset_stress"],
                "observed_claim_rate": 0.046,
                "observed_crush_rate": 0.052,
                "claim_z_score": 4.2,
                "extreme_risk_events": dirty_doc["extreme_risk_events"],
                "auto_trip": True,
            }
        )

        # Verify optimistic lock rejects stale version=1 after trip moved active version to 2
        stale_rejected = False
        try:
            coord.rollback_config({"expected_version": 1, "reason": "stale-attempt"})
        except StaleConfigVersionError:
            stale_rejected = True

        # Now rollback using active version=2
        active_ver = coord.get_state()["version"]
        rb_receipt = coord.rollback_config(
            {"expected_version": active_ver, "target_version": 1, "reason": "degraded-auto-recovery"}
        )

        # Empty bucket + zero-claim bucket eval
        uplift_res = coord.evaluate_uplift({"buckets": oos_doc["bucket_eval_cases"]})

        return {
            "mode": "degraded",
            "overlap_conflicts_detected": len(overlaps),
            "priority_winner": w_fwd["layer_stack_algo"].exp_id,
            "arbitration_order_invariant": order_invariant,
            "offset_sample_variance_non_negative": offset_stats.sample_variance >= 0.0,
            "zero_var_stddev_positive": zero_var_stats.stable_stddev > 0.0,
            "srm_detected": guard_res["srm"]["is_srm"],
            "extreme_ood_rejected": all(item["is_ood"] for item in guard_res["ood_checks"]),
            "tripped_to_version": guard_res["auto_trip_receipt"]["version"],
            "stale_version_rejected": stale_rejected,
            "rolled_back_version": rb_receipt["version"],
            "empty_bucket_status": uplift_res["uplift_report"]["summaries"]["empty_bucket"]["bucket_state"],
            "zero_claim_status": uplift_res["uplift_report"]["summaries"]["zero_claim_bucket"]["bucket_state"],
        }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pallet_load_ab.cli", description="LTL pallet A/B routing & breaker CLI")
    parser.add_argument("--db", help="Optional SQLite DB path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run healthy end-to-end demo workflow")
    sub.add_parser("degraded", help="Run degraded dirty-data & breaker rollback scenario")

    p_assign = sub.add_parser("assign", help="Assign LTL pallet requests from JSON input")
    p_assign.add_argument("--input", required=True, help="Path to requests JSON file")

    p_breaker = sub.add_parser("breaker", help="Evaluate guardrails or trip circuit breaker")
    p_breaker.add_argument("--input", help="Path to guardrail JSON payload")
    p_breaker.add_argument("--trip", action="store_true", help="Explicitly trip breaker")
    p_breaker.add_argument("--expected-version", type=int, default=1, help="Expected config version for trip")
    p_breaker.add_argument("--reason", default="cli-manual-trip", help="Trip reason")

    p_eval = sub.add_parser("eval", help="Evaluate uplift buckets or offline OOS probe")
    p_eval.add_argument("--input", required=True, help="Path to evaluation JSON file")
    p_eval.add_argument("--mode", choices=["uplift", "probe"], default="uplift", help="Evaluation mode")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        out = run_demo(db_path=args.db)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.command == "degraded":
        out = run_degraded(db_path=args.db)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    coord = PalletLoadABCoordinator(db_path=args.db)
    if args.command == "assign":
        doc = _load_json(args.input)
        out = coord.assign_requests(doc)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.command == "breaker":
        if args.trip:
            out = coord.trip_breaker({"expected_version": args.expected_version, "reason": args.reason})
        elif args.input:
            doc = _load_json(args.input)
            out = coord.evaluate_guardrail(doc)
        else:
            parser.error("breaker requires --input or --trip")
            return 2
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.command == "eval":
        doc = _load_json(args.input)
        if args.mode == "probe":
            root = _project_root()
            req_doc = _load_json(root / "sample_data" / "pallet_ab_requests.json")
            state = coord.get_state()
            probe = coord.oos_probe.run_full_probe(
                raw_requests=doc.get("requests") or req_doc["requests"],
                raw_layers=state["layers"],
                ood_cases=doc.get("ood_probe_requests") or [],
                raw_buckets=doc.get("bucket_eval_cases") or doc.get("buckets") or {},
                config_hash=state["config_hash"],
            )
            out = probe.to_dict()
        else:
            out = coord.evaluate_uplift(doc)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
