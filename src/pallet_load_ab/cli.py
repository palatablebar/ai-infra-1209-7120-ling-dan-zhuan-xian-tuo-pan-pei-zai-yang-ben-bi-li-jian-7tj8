"""Command-line interface supporting demo, degraded, assign, breaker, and eval."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from pallet_load_ab.ab_coordinator import PalletLoadABCoordinator, _project_root
from pallet_load_ab.claim_receipt_guard.contracts import VerificationPolicy
from pallet_load_ab.claim_receipt_guard.service import ClaimReceiptGuardService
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


def run_receipt_demo(db_path: str | None = None) -> dict[str, Any]:
    """Narrative demo for claim-receipt exactly-once, evidence verdict, tamper containment,
    adaptive verification posture and restart replay."""
    import sqlite3

    with tempfile.TemporaryDirectory() as tmpdir:
        resolved_db = db_path or str(Path(tmpdir) / "receipt_demo.sqlite3")
        coord = PalletLoadABCoordinator(db_path=resolved_db)
        guard = coord.receipt_guard
        checks: dict[str, bool] = {}
        details: dict[str, Any] = {}

        def receipt(cid: str, bucket: str, line: str, amount: float = 1000.0) -> dict[str, Any]:
            return {
                "claim_id": cid,
                "receipt_id": f"RCPT-{cid}",
                "line_id": line,
                "bucket": bucket,
                "variant_id": bucket,
                "experiment_id": "exp_stack_algo",
                "is_claim": True,
                "claim_amount": amount,
                "received_at_utc": "2026-12-08T10:00:00Z",
                "source": "dedicated-line-receipt-gateway",
            }

        # 1) Healthy scope: counts exactly match 50/30/20 bps -> balanced confirmed verdict.
        healthy: list[dict[str, Any]] = []
        for i in range(150):
            healthy.append(receipt(f"H-CTL-{i:04d}", "control", "LINE-HEALTHY"))
        for i in range(90):
            healthy.append(receipt(f"H-T3-{i:04d}", "treat_3d", "LINE-HEALTHY"))
        for i in range(60):
            healthy.append(receipt(f"H-L2-{i:04d}", "treat_layer", "LINE-HEALTHY"))
        hres = coord.evaluate_receipt_guardrail(
            {
                "receipts": healthy,
                "scope": "LINE-HEALTHY",
                "expected_bps": {"control": 5000, "treat_3d": 3000, "treat_layer": 2000},
                "min_samples": 30,
            }
        )
        hv = hres["verdict"]
        checks["healthy_balanced_confirmed"] = (
            hv["status"] == "BALANCED" and hv["mode"] == "CONFIRMED" and hv["should_trip"] is False
        )
        checks["healthy_300_first_receipts_ledgered"] = hres["ingest"]["accepted"] == 300

        # 2) Skewed risk scope (180/20 vs 50/50) plus four retransmissions of existing claims.
        risk: list[dict[str, Any]] = []
        for i in range(180):
            risk.append(receipt(f"R-CTL-{i:04d}", "control", "LINE-RISK"))
        for i in range(20):
            risk.append(receipt(f"R-T-{i:04d}", "treat", "LINE-RISK"))
        risk.extend([dict(risk[0]), dict(risk[50]), dict(risk[100]), dict(risk[180])])
        rres = coord.evaluate_receipt_guardrail(
            {
                "receipts": risk,
                "scope": "LINE-RISK",
                "expected_bps": {"control": 5000, "treat": 5000},
                "min_samples": 30,
            }
        )
        rv = rres["verdict"]
        checks["risk_imbalance_confirmed_actionable"] = (
            rv["is_imbalance"] is True and rv["mode"] == "CONFIRMED" and rv["should_trip"] is True
        )
        checks["retransmissions_counted_once"] = (
            rres["ingest"]["accepted"] == 200 and rres["ingest"]["duplicates"] == 4
        )
        details["risk_verdict_id"] = rv["verdict_id"]
        details["risk_p_value"] = rv["srm"]["p_value"]

        # 3) Tamper one risk receipt payload directly in SQLite; chain verification locates it.
        conn = sqlite3.connect(resolved_db)
        tampered_seq = int(
            conn.execute(
                "SELECT seq_id FROM claim_receipts WHERE claim_id = ?", ("R-CTL-0000",)
            ).fetchone()[0]
        )
        row = conn.execute(
            "SELECT payload_json FROM claim_receipts WHERE seq_id = ?", (tampered_seq,)
        ).fetchone()
        tampered_doc = json.loads(str(row[0]))
        tampered_doc["claim_amount"] = 9999999.0
        conn.execute(
            "UPDATE claim_receipts SET payload_json = ? WHERE seq_id = ?",
            (json.dumps(tampered_doc, sort_keys=True, separators=(",", ":")), tampered_seq),
        )
        conn.commit()
        conn.close()

        chain = guard.verify_chain().to_dict()
        checks["tamper_detected_at_exact_seq"] = (
            chain["valid"] is False
            and chain["broken_at_seq"] == tampered_seq
            and tampered_seq in chain["tampered_seqs"]
        )
        checks["prior_risk_verdict_propagated_taint"] = rv["verdict_id"] in chain["affected_verdict_ids"]
        details["tampered_seq"] = tampered_seq
        details["affected_verdict_ids"] = chain["affected_verdict_ids"]

        # 4) Attempt to trip on the tampered scope with auto_trip: must be blocked, no OPEN.
        version_before_block = coord.get_state()["version"]
        blocked = coord.evaluate_receipt_guardrail(
            {
                "scope": "LINE-RISK",
                "expected_bps": {"control": 5000, "treat": 5000},
                "min_samples": 30,
                "auto_trip": True,
            }
        )
        bv = blocked["verdict"]
        ba = blocked["breaker_action"]
        checks["tainted_verdict_cannot_trip"] = (
            bv["status"] == "TAINTED"
            and bv["trip_allowed"] is False
            and ba["action"] == "NO_TRIP"
            and ba["block_reason"] == "TAMPERED_EVIDENCE"
            and ba["trip_receipt"] is None
        )
        checks["breaker_not_open_after_block"] = coord.breaker_gate.state != "OPEN"
        checks["registry_version_unchanged_after_block"] = coord.get_state()["version"] == version_before_block

        # 5) An unaffected clean scope with a confirmed imbalance can still trip normally.
        recovery: list[dict[str, Any]] = []
        for i in range(180):
            recovery.append(receipt(f"K-CTL-{i:04d}", "control", "LINE-RECOVERY"))
        for i in range(20):
            recovery.append(receipt(f"K-T-{i:04d}", "treat", "LINE-RECOVERY"))
        kres = coord.evaluate_receipt_guardrail(
            {
                "receipts": recovery,
                "scope": "LINE-RECOVERY",
                "expected_bps": {"control": 5000, "treat": 5000},
                "min_samples": 30,
                "auto_trip": True,
            }
        )
        kv = kres["verdict"]
        ka = kres["breaker_action"]
        checks["unaffected_scope_still_trips"] = (
            kv["status"] == "IMBALANCE"
            and kv["trip_allowed"] is True
            and ka["tripped"] is True
            and kres["breaker_state"] == "OPEN"
        )
        checks["registry_version_advanced_on_clean_trip"] = (
            coord.get_state()["version"] == version_before_block + 1
        )

        # 6) Adaptive verification posture: provisional -> confirmed after reconciliation;
        #    overflow beyond the provisional budget suspends credible issuance.
        policy_db = str(Path(tmpdir) / "policy.sqlite3")
        pg = ClaimReceiptGuardService(
            db_path=policy_db,
            policy=VerificationPolicy(
                min_samples=1, sync_confirm_limit=0, provisional_limit=1000
            ),
        )
        for i in range(6):
            pg.ingest({"claim_id": f"PV-{i}", "bucket": "a" if i < 5 else "b"})
        pv = pg.adjudicate(expected_bps={"a": 5000, "b": 5000})
        checks["adaptive_provisional_verdict_issued"] = pv.mode == "PROVISIONAL" and pv.trip_allowed is False
        pg.reconcile_pending()
        pc = pg.adjudicate(expected_bps={"a": 5000, "b": 5000})
        checks["adaptive_confirmed_after_batch_verify"] = pc.mode == "CONFIRMED" and pc.trip_allowed is True

        suspend_db = str(Path(tmpdir) / "suspend.sqlite3")
        ps = ClaimReceiptGuardService(
            db_path=suspend_db,
            policy=VerificationPolicy(min_samples=1, sync_confirm_limit=0, provisional_limit=2),
        )
        for i in range(10):
            ps.ingest({"claim_id": f"SV-{i}", "bucket": "a"})
        sv = ps.adjudicate()
        checks["adaptive_suspend_on_backlog_overflow"] = (
            sv.mode == "SUSPENDED" and sv.status == "SUSPENDED" and sv.trip_allowed is False
        )

        # 7) Restart redelivery against the same durable DB: same claim stays one copy.
        coord2 = PalletLoadABCoordinator(db_path=resolved_db)
        replay_batch = coord2.receipt_guard.ingest_document(
            [receipt("R-CTL-0000", "control", "LINE-RISK")]
        )
        total_before_reopen = guard.stats_snapshot()["total_receipts"]
        total_after_replay = coord2.receipt_guard.stats_snapshot()["total_receipts"]
        checks["restart_redelivery_deduped"] = (
            replay_batch.accepted == 0 and replay_batch.duplicates == 1
        )
        checks["ledger_total_unchanged_by_replay"] = total_after_replay == total_before_reopen

        return {
            "mode": "receipt-demo",
            "all_passed": all(checks.values()),
            "checks": checks,
            "details": details,
            "final_breaker_state": coord.breaker_gate.state,
            "final_registry_version": coord.get_state()["version"],
            "receipt_total": guard.stats_snapshot()["total_receipts"],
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

    p_receipts = sub.add_parser(
        "receipts", help="Ingest dedicated-line claim receipts and emit evidenced imbalance verdict"
    )
    p_receipts.add_argument("--input", required=True, help="Path to claim receipts JSON file")
    p_receipts.add_argument("--verify", action="store_true", help="Verify the full receipt chain first")
    p_receipts.add_argument("--auto-trip", action="store_true", help="Trip the registry when verdict is actionable")

    sub.add_parser("receipt-demo", help="Run the claim-receipt guardrail narrative end to end")

    p_bench = sub.add_parser("receipt-bench", help="Compare p99 latency and RSS at 1x vs 10x ledger")
    p_bench.add_argument("--small", type=int, default=2000)
    p_bench.add_argument("--large", type=int, default=20000)
    p_bench.add_argument("--load", type=int, default=500)
    p_bench.add_argument("--p99-ratio-max", type=float, default=2.0)
    p_bench.add_argument("--rss-ratio-max", type=float, default=2.0)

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

    if args.command == "receipt-demo":
        out = run_receipt_demo(db_path=args.db)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if out["all_passed"] else 1

    if args.command == "receipt-bench":
        from pallet_load_ab.claim_receipt_guard.scale_bench import run_comparison

        report = run_comparison(
            ledger_small=args.small,
            ledger_large=args.large,
            load=args.load,
            p99_ratio_max=args.p99_ratio_max,
            rss_ratio_max=args.rss_ratio_max,
        )
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0 if report["passed"] else 1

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

    if args.command == "receipts":
        doc = _load_json(args.input)
        if args.verify:
            doc["verify_first"] = True
        if args.auto_trip:
            doc["auto_trip"] = True
        out = coord.evaluate_receipt_guardrail(doc)
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
