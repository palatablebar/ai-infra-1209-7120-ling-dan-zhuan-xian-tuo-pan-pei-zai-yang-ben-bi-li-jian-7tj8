"""Unit tests for pallet_oos_probe offline consistency, OOD recall, and bucket guardrails."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from pallet_load_ab.pallet_oos_probe import PalletOosProbeService

ROOT_DIR = Path(__file__).resolve().parents[1]
SEED_DOC = json.loads((ROOT_DIR / "configs" / "exp_layer_seed.json").read_text(encoding="utf-8"))
REQ_DOC = json.loads((ROOT_DIR / "sample_data" / "pallet_ab_requests.json").read_text(encoding="utf-8"))
OOS_DOC = json.loads((ROOT_DIR / "sample_data" / "pallet_oos_cases.json").read_text(encoding="utf-8"))


class TestPalletOosProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = PalletOosProbeService()
        self.layers = SEED_DOC["layers"]

    def test_batch_consistency_and_layer_orthogonality_pass(self) -> None:
        res = self.probe.probe_batch_consistency(
            raw_requests=REQ_DOC["requests"],
            raw_layers=self.layers,
            config_hash="probe-hash-1",
        )
        self.assertTrue(res.batch_invariance_ok)
        self.assertEqual(res.mismatches, 0)
        self.assertEqual(res.padding_isolated, 2)
        self.assertGreaterEqual(len(res.orthogonal_pair_checks), 3)
        self.assertTrue(all(c["orthogonal_ok"] for c in res.orthogonal_pair_checks))

    def test_ood_probe_achieves_full_recall_on_sample_cases(self) -> None:
        res = self.probe.probe_ood_cases(OOS_DOC["ood_probe_requests"], config_hash="probe-hash-1")
        self.assertEqual(res.total_cases, 3)
        self.assertEqual(res.expected_ood_count, 2)
        self.assertEqual(res.true_positives, 2)
        self.assertEqual(res.false_negatives, 0)
        self.assertEqual(res.false_positives, 0)
        self.assertAlmostEqual(res.ood_recall, 1.0, places=6)

    def test_bucket_guardrail_probe_verifies_empty_and_zero_claim_safety(self) -> None:
        res = self.probe.probe_bucket_guardrails(OOS_DOC["bucket_eval_cases"])
        self.assertTrue(res.empty_bucket_safe)
        self.assertTrue(res.zero_claim_safe)
        self.assertEqual(res.empty_bucket_statuses["empty_bucket"], "INSUFFICIENT_EMPTY_BUCKET")
        self.assertEqual(res.zero_claim_statuses["zero_claim_bucket"], "TREATMENT_ZERO_CLAIM")

    def test_full_probe_suite_passes_all_checks(self) -> None:
        report = self.probe.run_full_probe(
            raw_requests=REQ_DOC["requests"],
            raw_layers=self.layers,
            ood_cases=OOS_DOC["ood_probe_requests"],
            raw_buckets=OOS_DOC["bucket_eval_cases"],
            config_hash="probe-hash-1",
        )
        self.assertTrue(report.all_passed)
        as_dict = report.to_dict()
        self.assertEqual(as_dict["config_hash"], "probe-hash-1")

    def test_ood_probe_detects_extreme_logit_spike(self) -> None:
        extreme_case = [
            {
                "request_id": "OOS-EXTREME",
                "unit_key": "WB-EXT-99",
                "weight_kg": 4000.0,
                "volume_m3": 12.0,
                "fragility_grade": "MEDIUM",
                "crush_limit_kg": 6000.0,
                "origin_hub": "HUB-SHA-01",
                "dest_hub": "HUB-CAN-03",
                "vehicle_type": "9.6m_box",
                "request_ts_utc": "2026-06-15T10:00:00Z",
                "risk_logits": [-300.0, 290.0, 295.0, 310.0],
                "expected_ood": True,
            }
        ]
        res = self.probe.probe_ood_cases(extreme_case, config_hash="probe-hash-2")
        self.assertEqual(res.true_positives, 1)
        self.assertEqual(res.case_details[0]["recommended_action"], "BASELINE_CONSERVATIVE")

    def test_empty_only_buckets_handled_cleanly(self) -> None:
        res = self.probe.probe_bucket_guardrails(
            {
                "control": {"load_factors": [], "claim_rates": []},
                "treat": {"load_factors": [], "claim_rates": []},
            }
        )
        self.assertTrue(res.empty_bucket_safe)
        self.assertEqual(res.empty_bucket_statuses["treat"], "INSUFFICIENT_EMPTY_BUCKET")

    def test_single_layer_matrix_returns_empty_pair_checks(self) -> None:
        res = self.probe.probe_batch_consistency(
            raw_requests=REQ_DOC["requests"][:2],
            raw_layers=[self.layers[0]],
            config_hash="probe-single-layer",
        )
        self.assertTrue(res.batch_invariance_ok)
        self.assertEqual(res.orthogonal_pair_checks, [])


if __name__ == "__main__":
    unittest.main()
