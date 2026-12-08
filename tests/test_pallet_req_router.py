"""Unit tests for pallet_req_router normalization and deterministic salted routing."""

from __future__ import annotations

import unittest

from pallet_load_ab.pallet_req_router import (
    InvalidPalletRequestError,
    PalletReqRouterService,
    compute_salt_bucket,
    normalize_utc_timestamp,
)


def _sample_req(req_id: str = "REQ-1", unit_key: str = "WB-001", ts: str = "2026-06-15T08:00:00Z") -> dict:
    return {
        "request_id": req_id,
        "unit_key": unit_key,
        "weight_kg": 4500.0,
        "volume_m3": 16.0,
        "fragility_grade": "MEDIUM",
        "crush_limit_kg": 7000.0,
        "origin_hub": "HUB-SHA-01",
        "dest_hub": "HUB-CAN-02",
        "vehicle_type": "9.6m_box",
        "request_ts_utc": ts,
        "risk_logits": [3.0, 0.2, -0.5, -1.2],
    }


class TestPalletReqRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.router = PalletReqRouterService()
        self.salts = {
            "layer_stack_algo": "salt_stack_alpha",
            "layer_brace_policy": "salt_brace_beta",
        }

    def test_deterministic_salt_bucket_in_range(self) -> None:
        b1, t1 = compute_salt_bucket("salt_a", "WB-1001")
        b2, t2 = compute_salt_bucket("salt_a", "WB-1001")
        b3, _ = compute_salt_bucket("salt_b", "WB-1001")
        self.assertEqual((b1, t1), (b2, t2))
        self.assertTrue(0 <= b1 < 10000)
        self.assertNotEqual(b1, b3)

    def test_utc_timestamp_offset_normalization(self) -> None:
        utc_z = normalize_utc_timestamp("2026-06-15T08:30:00Z")
        utc_plus8 = normalize_utc_timestamp("2026-06-15T16:30:00+08:00")
        self.assertEqual(utc_z, utc_plus8)

    def test_batch_invariance_single_vs_mixed_padded_shuffled_batch(self) -> None:
        items = [
            _sample_req("REQ-A", "WB-ALPHA"),
            _sample_req("REQ-B", "WB-BETA"),
            _sample_req("REQ-C", "WB-GAMMA"),
        ]
        singles = {r["request_id"]: self.router.route_single(r, self.salts) for r in items}

        pad_req = {"request_id": "__PAD_1__", "is_padding": True}
        mixed = [pad_req, items[2], items[0], pad_req, items[1]]
        batch_out = self.router.route_batch(mixed, self.salts)

        self.assertEqual(batch_out[0].status, "PAD_ISOLATED")
        self.assertEqual(batch_out[3].status, "PAD_ISOLATED")
        for res in batch_out:
            if not res.is_padding:
                self.assertEqual(res.bucket_by_layer, singles[res.request_id].bucket_by_layer)
                self.assertEqual(res.hash_tokens, singles[res.request_id].hash_tokens)
                self.assertEqual(res.payload_ratio, singles[res.request_id].payload_ratio)

    def test_physical_ratios_computed_from_vehicle_spec(self) -> None:
        res = self.router.route_single(_sample_req(), self.salts)
        self.assertAlmostEqual(res.payload_ratio, 4500.0 / 18000.0, places=6)
        self.assertAlmostEqual(res.volume_ratio, 16.0 / 54.144, places=6)
        self.assertAlmostEqual(res.crush_pressure_ratio, (4500.0 * 0.5) / 7000.0, places=6)

    def test_invalid_fragility_grade_rejected(self) -> None:
        bad = _sample_req()
        bad["fragility_grade"] = "EXTREME_BAD"
        with self.assertRaises(InvalidPalletRequestError):
            self.router.parse_request(bad)

    def test_non_positive_weight_and_non_finite_logits_rejected(self) -> None:
        bad_weight = _sample_req()
        bad_weight["weight_kg"] = -10.0
        with self.assertRaises(InvalidPalletRequestError):
            self.router.parse_request(bad_weight)

        bad_logit = _sample_req()
        bad_logit["risk_logits"] = [1.0, float("nan")]
        with self.assertRaises(InvalidPalletRequestError):
            self.router.parse_request(bad_logit)

    def test_unknown_vehicle_type_marks_high_envelope_ratio(self) -> None:
        req = _sample_req()
        req["vehicle_type"] = "custom_unknown_van"
        req["weight_kg"] = 25000.0
        res = self.router.route_single(req, self.salts)
        self.assertGreater(res.payload_ratio, 2.0)


if __name__ == "__main__":
    unittest.main()
