"""Offline probe suite verifying orthogonal independence, OOD gating, and bucket safety."""

from __future__ import annotations

from typing import Any

from pallet_load_ab.damage_breaker_gate.service import DamageBreakerGateService
from pallet_load_ab.freight_uplift_eval.contracts import EMPTY_BUCKET, ZERO_CLAIM_BUCKET
from pallet_load_ab.freight_uplift_eval.service import FreightUpliftEvalService
from pallet_load_ab.pallet_oos_probe.contracts import (
    BatchConsistencyProbeResult,
    BucketGuardrailProbeResult,
    OODProbeResult,
    OfflineProbeReport,
)
from pallet_load_ab.pallet_req_router.service import PalletReqRouterService
from pallet_load_ab.stack_ortho_matrix.service import StackOrthoMatrixService


class PalletOosProbeService:
    """Executes offline consistency, OOD rejection, and empty/zero-claim bucket safety checks."""

    def __init__(
        self,
        router: PalletReqRouterService | None = None,
        matrix: StackOrthoMatrixService | None = None,
        breaker: DamageBreakerGateService | None = None,
        uplift_eval: FreightUpliftEvalService | None = None,
    ) -> None:
        self.router = router or PalletReqRouterService()
        self.matrix = matrix or StackOrthoMatrixService()
        self.breaker = breaker or DamageBreakerGateService()
        self.uplift_eval = uplift_eval or FreightUpliftEvalService()

    def probe_batch_consistency(
        self,
        raw_requests: list[dict[str, Any]],
        raw_layers: list[dict[str, Any]],
        config_hash: str,
    ) -> BatchConsistencyProbeResult:
        """Verify single vs shuffled/padded batch routing produces identical layer assignments."""
        salts = self.matrix.extract_layer_salts(raw_layers)

        single_outcomes: dict[str, dict[str, Any]] = {}
        for item in raw_requests:
            if item.get("is_padding"):
                continue
            routed = self.router.route_single(item, salts)
            ts_dt = self.router.parse_request(item).request_ts_utc
            assigned = self.matrix.assign_from_buckets(
                raw_layers, config_hash, routed.bucket_by_layer, ts_dt
            )
            single_outcomes[routed.request_id] = {
                "buckets": routed.bucket_by_layer,
                "selected": assigned.selected_by_layer,
            }

        pad_item = {
            "request_id": "__PROBE_PAD_01__",
            "is_padding": True,
            "request_ts_utc": "2026-06-15T00:00:00Z",
        }
        mixed_batch = [pad_item] + list(reversed(raw_requests)) + [pad_item]
        routed_batch = self.router.route_batch(mixed_batch, salts)

        mismatches = 0
        padding_isolated = 0
        for routed in routed_batch:
            if routed.is_padding:
                if routed.status == "PAD_ISOLATED" and not routed.bucket_by_layer:
                    padding_isolated += 1
                else:
                    mismatches += 1
                continue
            req_obj = next(r for r in raw_requests if r.get("request_id") == routed.request_id)
            ts_dt = self.router.parse_request(req_obj).request_ts_utc
            assigned = self.matrix.assign_from_buckets(
                raw_layers, config_hash, routed.bucket_by_layer, ts_dt
            )
            expected = single_outcomes.get(routed.request_id)
            if expected is None or expected["buckets"] != routed.bucket_by_layer or expected["selected"] != assigned.selected_by_layer:
                mismatches += 1

        # Orthogonal layer cross-tabulation over deterministic synthetic unit keys.
        pair_checks = self._check_layer_orthogonality(raw_layers, config_hash)

        return BatchConsistencyProbeResult(
            checked_requests=len(single_outcomes),
            padding_isolated=padding_isolated,
            mismatches=mismatches,
            batch_invariance_ok=(mismatches == 0),
            orthogonal_pair_checks=pair_checks,
        )

    def _check_layer_orthogonality(
        self,
        raw_layers: list[dict[str, Any]],
        config_hash: str,
        sample_units: int = 240,
    ) -> list[dict[str, Any]]:
        salts = self.matrix.extract_layer_salts(raw_layers)
        layer_ids = sorted(salts)
        if len(layer_ids) < 2:
            return []

        compiled, _ = self.matrix.compile_layers(raw_layers, config_hash, reject_overlaps=False)
        exp_by_layer = {layer.layer_id: layer.experiments[0] for layer in compiled if layer.experiments}
        if len(exp_by_layer) < 2:
            return []

        per_unit_variants: list[dict[str, str]] = []
        for idx in range(sample_units):
            unit = f"WB-ORTHO-{idx:04d}"
            row: dict[str, str] = {}
            for lid in layer_ids:
                if lid not in exp_by_layer:
                    continue
                bucket, _ = self.router.route_single(
                    {
                        "request_id": f"SYN-{idx}",
                        "unit_key": unit,
                        "weight_kg": 1000.0,
                        "volume_m3": 4.0,
                        "fragility_grade": "LOW",
                        "crush_limit_kg": 2000.0,
                        "origin_hub": "H1",
                        "dest_hub": "H2",
                        "vehicle_type": "9.6m_box",
                        "request_ts_utc": "2026-06-15T00:00:00Z",
                    },
                    {lid: salts[lid]},
                ).bucket_by_layer[lid], ""
                # Re-use direct bucket mapping cleanly:
                row[lid] = exp_by_layer[lid].select_variant(bucket).variant_id
            per_unit_variants.append(row)

        checks: list[dict[str, Any]] = []
        for i in range(len(layer_ids)):
            for j in range(i + 1, len(layer_ids)):
                la, lb = layer_ids[i], layer_ids[j]
                if la not in exp_by_layer or lb not in exp_by_layer:
                    continue
                joint_counts: dict[tuple[str, str], int] = {}
                ca: dict[str, int] = {}
                cb: dict[str, int] = {}
                for row in per_unit_variants:
                    va, vb = row[la], row[lb]
                    joint_counts[(va, vb)] = joint_counts.get((va, vb), 0) + 1
                    ca[va] = ca.get(va, 0) + 1
                    cb[vb] = cb.get(vb, 0) + 1
                max_abs_dev = 0.0
                for va, cnt_a in ca.items():
                    for vb, cnt_b in cb.items():
                        expected_joint = (cnt_a * cnt_b) / sample_units
                        observed_joint = joint_counts.get((va, vb), 0)
                        max_abs_dev = max(max_abs_dev, abs(observed_joint - expected_joint) / sample_units)
                checks.append(
                    {
                        "layer_a": la,
                        "layer_b": lb,
                        "sample_units": sample_units,
                        "max_joint_deviation": round(max_abs_dev, 6),
                        "orthogonal_ok": max_abs_dev < 0.05,
                    }
                )
        return checks

    def probe_ood_cases(
        self,
        raw_cases: list[dict[str, Any]],
        config_hash: str,
    ) -> OODProbeResult:
        """Verify OOD free-energy and physical envelope rejection against expected labels."""
        tp = 0
        fp = 0
        fn = 0
        expected_ood_total = 0
        detected_ood_total = 0
        details: list[dict[str, Any]] = []

        for raw in raw_cases:
            routed = self.router.route_single(raw, {})
            known_vehicle = routed.payload_ratio <= 10.0 and raw.get("vehicle_type") in self.router.vehicle_specs
            logits = raw.get("risk_logits", [2.5, 0.1, -0.4, -1.0])
            assessment = self.breaker.assess_request_ood(
                request_id=routed.request_id,
                risk_logits=logits,
                payload_ratio=routed.payload_ratio,
                volume_ratio=routed.volume_ratio,
                crush_pressure_ratio=routed.crush_pressure_ratio,
                config_hash=config_hash,
                known_vehicle=known_vehicle,
            )
            expected_ood = bool(raw.get("expected_ood", False))
            if expected_ood:
                expected_ood_total += 1
            if assessment.is_ood:
                detected_ood_total += 1
            if expected_ood and assessment.is_ood:
                tp += 1
            elif not expected_ood and assessment.is_ood:
                fp += 1
            elif expected_ood and not assessment.is_ood:
                fn += 1

            details.append(
                {
                    "request_id": routed.request_id,
                    "expected_ood": expected_ood,
                    "detected_ood": assessment.is_ood,
                    "free_energy": round(assessment.free_energy, 6),
                    "reason_codes": list(assessment.reason_codes),
                    "recommended_action": assessment.recommended_action,
                }
            )

        recall = (tp / expected_ood_total) if expected_ood_total > 0 else 1.0
        return OODProbeResult(
            total_cases=len(raw_cases),
            expected_ood_count=expected_ood_total,
            detected_ood_count=detected_ood_total,
            true_positives=tp,
            false_positives=fp,
            false_negatives=fn,
            ood_recall=recall,
            case_details=details,
        )

    def probe_bucket_guardrails(
        self,
        raw_buckets: dict[str, dict[str, Any]],
        control_key: str = "control",
    ) -> BucketGuardrailProbeResult:
        """Verify empty buckets and zero-claim buckets evaluate without division errors."""
        report = self.uplift_eval.evaluate_buckets(raw_buckets, control_key=control_key)
        empty_statuses: dict[str, str] = {}
        zero_statuses: dict[str, str] = {}
        empty_safe = True
        zero_safe = True

        for name, summary in report.summaries.items():
            comp = report.comparisons.get(name)
            if summary.bucket_state == EMPTY_BUCKET:
                empty_statuses[name] = comp.status if comp else EMPTY_BUCKET
                if summary.mean_load_factor is not None or summary.mean_claim_rate is not None:
                    empty_safe = False
                if comp and comp.status != "INSUFFICIENT_EMPTY_BUCKET":
                    empty_safe = False
            elif summary.bucket_state == ZERO_CLAIM_BUCKET:
                zero_statuses[name] = comp.claim_delta_status if comp else ZERO_CLAIM_BUCKET
                if summary.mean_claim_rate != 0.0:
                    zero_safe = False

        return BucketGuardrailProbeResult(
            empty_bucket_safe=empty_safe,
            zero_claim_safe=zero_safe,
            empty_bucket_statuses=empty_statuses,
            zero_claim_statuses=zero_statuses,
        )

    def run_full_probe(
        self,
        raw_requests: list[dict[str, Any]],
        raw_layers: list[dict[str, Any]],
        ood_cases: list[dict[str, Any]],
        raw_buckets: dict[str, dict[str, Any]],
        config_hash: str,
    ) -> OfflineProbeReport:
        batch_res = self.probe_batch_consistency(raw_requests, raw_layers, config_hash)
        ood_res = self.probe_ood_cases(ood_cases, config_hash)
        bucket_res = self.probe_bucket_guardrails(raw_buckets)
        all_ok = (
            batch_res.batch_invariance_ok
            and all(c["orthogonal_ok"] for c in batch_res.orthogonal_pair_checks)
            and ood_res.false_negatives == 0
            and bucket_res.empty_bucket_safe
            and bucket_res.zero_claim_safe
        )
        return OfflineProbeReport(
            config_hash=config_hash,
            batch_consistency=batch_res,
            ood_probe=ood_res,
            bucket_guardrail=bucket_res,
            all_passed=all_ok,
        )
