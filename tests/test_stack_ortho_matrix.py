"""Unit tests for stack_ortho_matrix priority arbitration, windows, and BPS conservation."""

from __future__ import annotations

import unittest

from pallet_load_ab.stack_ortho_matrix import (
    InvalidExperimentMatrixError,
    StackOrthoMatrixService,
    TOTAL_BPS,
    WindowOverlapError,
    allocate_bps_largest_remainder,
    intervals_overlap,
    parse_utc_dt,
)


class TestStackOrthoMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.matrix = StackOrthoMatrixService()

    def test_largest_remainder_conserves_exact_10000_bps(self) -> None:
        allocs = allocate_bps_largest_remainder(
            [
                {"variant_id": "v_alpha", "weight": 1},
                {"variant_id": "v_beta", "weight": 1},
                {"variant_id": "v_gamma", "weight": 1},
                {"variant_id": "v_delta", "weight": 0.1234},
                {"variant_id": "v_eps", "weight": 0.5678},
            ]
        )
        self.assertEqual(sum(v.bps for v in allocs), TOTAL_BPS)
        self.assertEqual(allocs[0].start_bps, 0)
        self.assertEqual(allocs[-1].end_bps, TOTAL_BPS)

    def test_half_open_window_touching_endpoints_not_overlapping(self) -> None:
        a_s = parse_utc_dt("2026-06-01T00:00:00Z")
        a_e = parse_utc_dt("2026-06-15T00:00:00Z")
        b_s = parse_utc_dt("2026-06-15T08:00:00+08:00")  # exact 2026-06-15T00:00:00Z
        b_e = parse_utc_dt("2026-06-30T00:00:00Z")
        self.assertFalse(intervals_overlap(a_s, a_e, b_s, b_e))

        c_s = parse_utc_dt("2026-06-14T23:59:59Z")
        self.assertTrue(intervals_overlap(a_s, a_e, c_s, b_e))

    def test_overlapping_windows_detected_and_rejected_when_strict(self) -> None:
        layers = [
            {
                "layer_id": "layer_stack_algo",
                "layer_salt": "s1",
                "mutex_domain": "mutex_heavy",
                "experiments": [
                    {
                        "exp_id": "exp_1",
                        "priority_rank": 100,
                        "start_utc": "2026-06-01T00:00:00Z",
                        "end_utc": "2026-06-20T00:00:00Z",
                        "variants": [{"variant_id": "c", "weight": 1.0}],
                    },
                    {
                        "exp_id": "exp_2",
                        "priority_rank": 200,
                        "start_utc": "2026-06-10T00:00:00Z",
                        "end_utc": "2026-06-25T00:00:00Z",
                        "variants": [{"variant_id": "t", "weight": 1.0}],
                    },
                ],
            }
        ]
        with self.assertRaises(WindowOverlapError) as ctx:
            self.matrix.compile_layers(layers, "cfg-overlap", reject_overlaps=True)
        self.assertEqual(len(ctx.exception.conflicts), 1)

    def test_order_independent_priority_arbitration_across_mutex_domain(self) -> None:
        exps_forward = [
            {
                "exp_id": "exp_low",
                "priority_rank": 50,
                "start_utc": "2026-06-01T00:00:00Z",
                "end_utc": "2026-07-01T00:00:00Z",
                "variants": [{"variant_id": "low_v", "weight": 1.0}],
            },
            {
                "exp_id": "exp_high",
                "priority_rank": 250,
                "start_utc": "2026-06-10T00:00:00Z",
                "end_utc": "2026-06-20T00:00:00Z",
                "variants": [{"variant_id": "high_v", "weight": 1.0}],
            },
        ]
        layers_fwd = [
            {"layer_id": "layer_a", "layer_salt": "sa", "mutex_domain": "dom_x", "experiments": [exps_forward[0]]},
            {"layer_id": "layer_b", "layer_salt": "sb", "mutex_domain": "dom_x", "experiments": [exps_forward[1]]},
        ]
        layers_rev = list(reversed(layers_fwd))

        ts = parse_utc_dt("2026-06-15T12:00:00Z")
        m_fwd = StackOrthoMatrixService()
        m_rev = StackOrthoMatrixService()
        out_fwd = m_fwd.assign_from_buckets(layers_fwd, "h1", {"layer_a": 100, "layer_b": 100}, ts)
        out_rev = m_rev.assign_from_buckets(layers_rev, "h2", {"layer_a": 100, "layer_b": 100}, ts)

        self.assertEqual(out_fwd.selected_by_layer, out_rev.selected_by_layer)
        self.assertIn("layer_b", out_fwd.selected_by_layer)
        self.assertNotIn("layer_a", out_fwd.selected_by_layer)
        self.assertEqual(out_fwd.conflicts[0].winner_exp_id, "exp_high")
        self.assertEqual(out_fwd.conflicts[0].suppressed_exp_ids, ("exp_low",))

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        layers = [
            {
                "layer_id": "layer_brace_policy",
                "layer_salt": "sb",
                "experiments": [
                    {
                        "exp_id": "exp_b",
                        "priority_rank": 10,
                        "start_utc": "2026-01-01T00:00:00Z",
                        "end_utc": "2027-01-01T00:00:00Z",
                        "variants": [{"variant_id": "std", "weight": 0.6}, {"variant_id": "air", "weight": 0.4}],
                    }
                ],
            }
        ]
        ts = parse_utc_dt("2026-06-15T12:00:00Z")
        first = self.matrix.assign_from_buckets(layers, "hash-v1", {"layer_brace_policy": 2500}, ts)
        second = self.matrix.assign_from_buckets(layers, "hash-v1", {"layer_brace_policy": 2500}, ts)
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        self.matrix.invalidate_cache("hash-v2")
        third = self.matrix.assign_from_buckets(layers, "hash-v2", {"layer_brace_policy": 2500}, ts)
        self.assertFalse(third.cache_hit)
        self.assertEqual(self.matrix.cache_stats()["invalidation_count"], 1)

    def test_half_open_end_boundary_excludes_exact_end_timestamp(self) -> None:
        layers = [
            {
                "layer_id": "l1",
                "layer_salt": "s1",
                "experiments": [
                    {
                        "exp_id": "e1",
                        "priority_rank": 10,
                        "start_utc": "2026-06-01T00:00:00Z",
                        "end_utc": "2026-06-10T00:00:00Z",
                        "variants": [{"variant_id": "v1", "weight": 1.0}],
                    }
                ],
            }
        ]
        at_start = self.matrix.assign_from_buckets(layers, "hb", {"l1": 0}, parse_utc_dt("2026-06-01T00:00:00Z"))
        at_end = self.matrix.assign_from_buckets(layers, "hb", {"l1": 0}, parse_utc_dt("2026-06-10T00:00:00Z"))
        self.assertIn("l1", at_start.selected_by_layer)
        self.assertEqual(at_end.selected_by_layer, {})

    def test_invalid_window_end_before_start_rejected(self) -> None:
        bad_layers = [
            {
                "layer_id": "l1",
                "layer_salt": "s1",
                "experiments": [
                    {
                        "exp_id": "e_bad",
                        "start_utc": "2026-06-10T00:00:00Z",
                        "end_utc": "2026-06-10T00:00:00Z",
                        "variants": [{"variant_id": "v1", "weight": 1.0}],
                    }
                ],
            }
        ]
        with self.assertRaises(InvalidExperimentMatrixError):
            self.matrix.compile_layers(bad_layers, "h-bad")


if __name__ == "__main__":
    unittest.main()
