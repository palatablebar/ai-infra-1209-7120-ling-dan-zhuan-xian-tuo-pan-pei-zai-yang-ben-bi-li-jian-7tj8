"""End-to-end integration tests covering CLI, HTTP JSON API, WAL recovery, and full pipeline."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from pallet_load_ab.cli import main as cli_main, run_degraded, run_demo
from pallet_load_ab.server import create_server

ROOT_DIR = Path(__file__).resolve().parents[1]


def _http_request(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEndPalletLoadAB(unittest.TestCase):
    def test_cli_demo_and_degraded_scenarios(self) -> None:
        demo_out = run_demo()
        self.assertEqual(demo_out["srm_status"], "SRM_PASS")
        self.assertTrue(demo_out["offline_probe_passed"])
        self.assertTrue(demo_out["ledger_chain_valid"])

        deg_out = run_degraded()
        self.assertEqual(deg_out["overlap_conflicts_detected"], 1)
        self.assertEqual(deg_out["priority_winner"], "exp_high_prio_safety")
        self.assertTrue(deg_out["arbitration_order_invariant"])
        self.assertTrue(deg_out["offset_sample_variance_non_negative"])
        self.assertTrue(deg_out["zero_var_stddev_positive"])
        self.assertTrue(deg_out["srm_detected"])
        self.assertTrue(deg_out["extreme_ood_rejected"])
        self.assertTrue(deg_out["stale_version_rejected"])
        self.assertEqual(deg_out["empty_bucket_status"], "EMPTY_BUCKET")
        self.assertEqual(deg_out["zero_claim_status"], "ZERO_CLAIM_BUCKET")

    def test_cli_subcommands_assign_breaker_eval(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = str(Path(tmpdir) / "cli.sqlite3")
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(
                    cli_main(["--db", db, "assign", "--input", str(ROOT_DIR / "sample_data" / "pallet_ab_requests.json")]),
                    0,
                )
                self.assertEqual(
                    cli_main(["--db", db, "breaker", "--input", str(ROOT_DIR / "sample_data" / "claim_guardrail_dirty.json")]),
                    0,
                )
                self.assertEqual(
                    cli_main(["--db", db, "eval", "--mode", "probe", "--input", str(ROOT_DIR / "sample_data" / "pallet_oos_cases.json")]),
                    0,
                )

    def test_http_api_full_lifecycle_and_error_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = str(Path(tmpdir) / "http_e2e.sqlite3")
            server = create_server(host="127.0.0.1", port=0, db_path=db)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                st, health = _http_request(f"{base}/healthz")
                self.assertEqual(st, 200)
                self.assertEqual(health["status"], "ok")

                st, routes = _http_request(f"{base}/routes")
                self.assertEqual(st, 200)
                self.assertEqual(len(routes["routes"]), 10)

                # Assign requests
                req_doc = json.loads((ROOT_DIR / "sample_data" / "pallet_ab_requests.json").read_text(encoding="utf-8"))
                st, assign_out = _http_request(f"{base}/api/ab/assign", method="POST", payload=req_doc)
                self.assertEqual(st, 200)
                self.assertEqual(assign_out["count"], 6)

                # Invalid request returns HTTP 400 JSON
                st, bad_out = _http_request(f"{base}/api/ab/assign", method="POST", payload={"requests": [{"request_id": ""}]})
                self.assertEqual(st, 400)
                self.assertIn("error", bad_out)

                # Guardrail + trip
                dirty_doc = json.loads((ROOT_DIR / "sample_data" / "claim_guardrail_dirty.json").read_text(encoding="utf-8"))
                st, guard_out = _http_request(
                    f"{base}/api/ab/guardrail",
                    method="POST",
                    payload={
                        "srm_observation": dirty_doc["srm_observation"],
                        "claim_series": dirty_doc["claim_series_offset_stress"],
                        "observed_claim_rate": 0.045,
                        "observed_crush_rate": 0.050,
                        "extreme_risk_events": dirty_doc["extreme_risk_events"],
                    },
                )
                self.assertEqual(st, 200)
                self.assertTrue(guard_out["breaker_decision"]["should_trip"])

                st, trip_out = _http_request(
                    f"{base}/api/ab/trip",
                    method="POST",
                    payload={"expected_version": 1, "reason": "http-claim-spike"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(trip_out["version"], 2)

                # Stale publish returns HTTP 409 JSON
                st_state, cur_state = _http_request(f"{base}/api/exp/state")
                self.assertEqual(st_state, 200)
                st, stale_out = _http_request(
                    f"{base}/api/exp/publish",
                    method="POST",
                    payload={"expected_version": 1, "layers": cur_state["layers"], "reason": "stale"},
                )
                self.assertEqual(st, 409)
                self.assertEqual(stale_out["code"], "STALE_VERSION")

                # Rollback to version 1 using expected_version=2
                st, rb_out = _http_request(
                    f"{base}/api/exp/rollback",
                    method="POST",
                    payload={"expected_version": 2, "target_version": 1, "reason": "restore"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(rb_out["version"], 3)

                # Uplift eval
                oos_doc = json.loads((ROOT_DIR / "sample_data" / "pallet_oos_cases.json").read_text(encoding="utf-8"))
                st, eval_out = _http_request(
                    f"{base}/api/eval/uplift",
                    method="POST",
                    payload={"buckets": oos_doc["bucket_eval_cases"]},
                )
                self.assertEqual(st, 200)
                self.assertEqual(eval_out["uplift_report"]["empty_bucket_count"], 1)

                # Ledger chain
                st, chain_out = _http_request(f"{base}/api/ledger/chain")
                self.assertEqual(st, 200)
                self.assertTrue(chain_out["summary"]["chain_valid"])
                self.assertGreaterEqual(chain_out["summary"]["total_entries"], 8)
            finally:
                server.shutdown()
                server.server_close()

    def test_http_malformed_json_returns_400(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = str(Path(tmpdir) / "bad_json.sqlite3")
            server = create_server(host="127.0.0.1", port=0, db_path=db)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/ab/assign",
                    data=b"{not-valid-json",
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=5)
                self.assertEqual(ctx.exception.code, 400)
                body = json.loads(ctx.exception.read().decode("utf-8"))
                self.assertEqual(body["code"], "INVALID_REQUEST")
            finally:
                server.shutdown()
                server.server_close()

    def test_http_publish_overlap_window_returns_400(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = str(Path(tmpdir) / "overlap.sqlite3")
            server = create_server(host="127.0.0.1", port=0, db_path=db)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                _, cur_state = _http_request(f"{base}/api/exp/state")
                layers = cur_state["layers"]
                layers[0]["experiments"].append(
                    {
                        "exp_id": "exp_overlap_test",
                        "priority_rank": 150,
                        "start_utc": "2026-06-01T00:00:00Z",
                        "end_utc": "2026-08-01T00:00:00Z",
                        "status": "ACTIVE",
                        "variants": [{"variant_id": "a", "weight": 0.5}, {"variant_id": "b", "weight": 0.5}],
                    }
                )
                st, err = _http_request(
                    f"{base}/api/exp/publish",
                    method="POST",
                    payload={"expected_version": 1, "layers": layers, "reason": "overlap"},
                )
                self.assertEqual(st, 400)
                self.assertEqual(err["code"], "WINDOW_OVERLAP")
            finally:
                server.shutdown()
                server.server_close()

    def test_sqlite_wal_persistence_across_coordinator_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db = str(Path(tmpdir) / "persist.sqlite3")
            from pallet_load_ab.ab_coordinator import PalletLoadABCoordinator

            c1 = PalletLoadABCoordinator(db_path=db)
            c1.trip_breaker({"expected_version": 1, "reason": "persist-check"})
            c2 = PalletLoadABCoordinator(db_path=db)
            state2 = c2.get_state()
            self.assertEqual(state2["version"], 2)
            self.assertEqual(state2["status"], "TRIPPED")
            self.assertTrue(c2.get_ledger_chain()["summary"]["chain_valid"])


if __name__ == "__main__":
    unittest.main()
