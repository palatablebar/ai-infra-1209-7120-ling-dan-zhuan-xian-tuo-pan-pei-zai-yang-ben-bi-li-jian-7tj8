"""Unit tests for srm_claim_monitor chi-square SRM test and Welford online variance."""

from __future__ import annotations

import math
import unittest

from pallet_load_ab.srm_claim_monitor import (
    InvalidMonitorInputError,
    SrmClaimMonitorService,
    WelfordClaimAccumulator,
    chi2_sf,
)


class TestSrmClaimMonitor(unittest.TestCase):
    def setUp(self) -> None:
        self.monitor = SrmClaimMonitorService(alpha=0.001, variance_eps=1e-9)

    def test_srm_passes_under_balanced_traffic(self) -> None:
        res = self.monitor.check_srm(
            expected_bps={"ctrl": 5000, "treat_a": 3000, "treat_b": 2000},
            observed_counts={"ctrl": 5015, "treat_a": 2990, "treat_b": 1995},
        )
        self.assertFalse(res.is_srm)
        self.assertEqual(res.status, "SRM_PASS")
        self.assertGreater(res.p_value, 0.5)

    def test_srm_detects_skewed_traffic_ratio(self) -> None:
        res = self.monitor.check_srm(
            expected_bps={"ctrl": 5000, "treat_a": 3000, "treat_b": 2000},
            observed_counts={"ctrl": 4300, "treat_a": 3600, "treat_b": 2100},
        )
        self.assertTrue(res.is_srm)
        self.assertEqual(res.status, "SRM_IMBALANCE")
        self.assertLess(res.p_value, 1e-10)

    def test_srm_zero_traffic_returns_no_traffic_status(self) -> None:
        res = self.monitor.check_srm(
            expected_bps={"ctrl": 5000, "treat": 5000},
            observed_counts={"ctrl": 0, "treat": 0},
        )
        self.assertEqual(res.status, "NO_TRAFFIC")
        self.assertFalse(res.is_srm)
        self.assertEqual(res.total_observed, 0)

    def test_large_constant_offset_prevents_catastrophic_cancellation(self) -> None:
        base = 1e6
        offsets = [0.012, 0.015, 0.014, 0.018, 0.041, 0.044]
        shifted = [base + d for d in offsets]

        stats_raw = self.monitor.summarize_series(offsets)
        stats_shifted = self.monitor.summarize_series(shifted)

        self.assertGreaterEqual(stats_shifted.sample_variance, 0.0)
        self.assertAlmostEqual(stats_shifted.sample_variance, stats_raw.sample_variance, places=10)
        self.assertAlmostEqual(stats_shifted.latest_z_score, stats_raw.latest_z_score, places=6)

    def test_constant_zero_variance_series_no_zero_division(self) -> None:
        series = [0.0125, 0.0125, 0.0125, 0.0125, 0.0125]
        out = self.monitor.normalize_observations(series)
        stats = out["stats"]
        self.assertTrue(stats["is_zero_variance"])
        self.assertEqual(stats["sample_variance"], 0.0)
        self.assertAlmostEqual(
            self.monitor.summarize_series(series).stable_stddev,
            math.sqrt(1e-9),
            places=12,
        )
        self.assertAlmostEqual(stats["stable_stddev"], math.sqrt(1e-9), places=7)
        self.assertTrue(all(math.isfinite(z) and z == 0.0 for z in out["z_scores"]))

    def test_parallel_welford_merge_matches_single_pass(self) -> None:
        full_series = [0.010, 0.014, 0.018, 0.012, 0.025, 0.019, 0.011]
        single = WelfordClaimAccumulator()
        single.extend(full_series)

        left = WelfordClaimAccumulator()
        left.extend(full_series[:3])
        right = WelfordClaimAccumulator()
        right.extend(full_series[3:])
        merged = left.merge(right)

        self.assertEqual(merged.count, single.count)
        self.assertAlmostEqual(merged.mean, single.mean, places=12)
        self.assertAlmostEqual(merged.sample_variance, single.sample_variance, places=12)

    def test_chi2_survival_function_known_quantiles_and_validation(self) -> None:
        # For df=1, chi2=3.8414588 corresponds to p ~= 0.05
        self.assertAlmostEqual(chi2_sf(3.8414588, 1), 0.05, places=4)
        # For df=2, chi2=5.9914645 corresponds to p ~= 0.05
        self.assertAlmostEqual(chi2_sf(5.9914645, 2), 0.05, places=4)
        with self.assertRaises(InvalidMonitorInputError):
            self.monitor.check_srm({"only_one": 10000}, {"only_one": 10})


if __name__ == "__main__":
    unittest.main()
