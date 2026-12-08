"""Top-level orchestrator wiring all 8 independent LTL A/B subsystems."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from pallet_load_ab.claim_receipt_guard.contracts import VerificationPolicy
from pallet_load_ab.claim_receipt_guard.service import ClaimReceiptGuardService
from pallet_load_ab.damage_breaker_gate.contracts import BreakerPolicy, InvalidBreakerInputError
from pallet_load_ab.damage_breaker_gate.service import DamageBreakerGateService
from pallet_load_ab.freight_uplift_eval.service import FreightUpliftEvalService
from pallet_load_ab.ltl_ab_ledger.service import LtlAbLedgerService
from pallet_load_ab.pallet_exp_registry.service import PalletExpRegistryService
from pallet_load_ab.pallet_oos_probe.service import PalletOosProbeService
from pallet_load_ab.pallet_req_router.service import PalletReqRouterService, normalize_utc_timestamp
from pallet_load_ab.pallet_wal_db import PalletWalDB, StaleConfigVersionError, VersionNotFoundError
from pallet_load_ab.srm_claim_monitor.service import SrmClaimMonitorService
from pallet_load_ab.stack_ortho_matrix.service import StackOrthoMatrixService


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_policy_path() -> Path:
    env_val = os.environ.get("PALLET_AB_POLICY")
    return Path(env_val) if env_val else _project_root() / "configs" / "pallet_ab_policy.json"


def default_seed_path() -> Path:
    env_val = os.environ.get("PALLET_AB_SEED")
    return Path(env_val) if env_val else _project_root() / "configs" / "exp_layer_seed.json"


def default_db_path() -> Path:
    env_val = os.environ.get("PALLET_AB_DB")
    return Path(env_val) if env_val else _project_root() / "data" / "pallet_load_ab.sqlite3"


class PalletLoadABCoordinator:
    """Facade coordinating request routing, matrix arbitration, guardrails, registry, and ledger."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        self.policy_path = Path(policy_path) if policy_path else default_policy_path()
        self.seed_path = Path(seed_path) if seed_path else default_seed_path()
        resolved_db = db_path if db_path is not None else default_db_path()

        policy_data = json.loads(self.policy_path.read_text(encoding="utf-8"))
        seed_data = json.loads(self.seed_path.read_text(encoding="utf-8"))

        self.db = PalletWalDB(resolved_db)
        self.router = PalletReqRouterService.from_policy_dict(policy_data)
        self.matrix = StackOrthoMatrixService()
        self.srm_monitor = SrmClaimMonitorService(
            alpha=float(policy_data.get("srm_alpha", 0.001)),
            variance_eps=float(policy_data.get("variance_eps", 1e-9)),
        )
        self.breaker_gate = DamageBreakerGateService(policy=BreakerPolicy.from_dict(policy_data))
        self.uplift_eval = FreightUpliftEvalService()
        self.ledger = LtlAbLedgerService(db=self.db)
        self.registry = PalletExpRegistryService(
            db=self.db,
            stack_matrix=self.matrix,
            breaker_gate=self.breaker_gate,
            ledger=self.ledger,
        )
        self.registry.initialize_from_seed(seed_data, policy_data=policy_data)
        self.oos_probe = PalletOosProbeService(
            router=self.router,
            matrix=self.matrix,
            breaker=self.breaker_gate,
            uplift_eval=self.uplift_eval,
        )
        receipt_policy = VerificationPolicy.from_dict(policy_data.get("receipt_guard"))
        self.receipt_guard = ClaimReceiptGuardService(
            db_path=resolved_db,
            policy=receipt_policy,
            srm_monitor=self.srm_monitor,
            breaker_gate=self.breaker_gate,
            registry=self.registry,
        )

    def get_state(self) -> dict[str, Any]:
        snap = self.registry.get_state()
        data = snap.to_dict()
        data["versions"] = [
            {
                "version": v["version"],
                "config_hash": v["config_hash"],
                "status": v["status"],
                "reason": v["reason"],
                "is_active": v["is_active"],
            }
            for v in self.db.list_versions()
        ]
        data["breaker_events"] = self.db.list_breaker_events()
        data["invalidation_logs"] = self.db.list_invalidation_logs()
        return data

    def assign_requests(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Assign single or batch LTL pallet requests across orthogonal layers with OOD gating."""
        if not isinstance(payload, dict):
            raise ValueError("assignment payload must be a JSON object")

        if "requests" in payload:
            raw_list = payload["requests"]
            if not isinstance(raw_list, list) or not raw_list:
                raise ValueError("requests must be a non-empty list")
        elif "request" in payload and isinstance(payload["request"], dict):
            raw_list = [payload["request"]]
        elif "request_id" in payload:
            raw_list = [payload]
        else:
            raise ValueError("payload must include 'requests' list or a single request object")

        state = self.registry.get_state()
        salts = self.matrix.extract_layer_salts(state.layers)
        routed_list = self.router.route_batch(raw_list, salts)

        assignments: list[dict[str, Any]] = []
        for raw_req, routed in zip(raw_list, routed_list):
            if routed.is_padding:
                assignments.append(
                    {
                        "routing": routed.to_dict(),
                        "arbitration": None,
                        "ood_assessment": None,
                        "effective_mode": "PAD_ISOLATED",
                    }
                )
                continue

            ts_dt = normalize_utc_timestamp(routed.request_ts_utc)
            arb = self.matrix.assign_from_buckets(
                state.layers, state.config_hash, routed.bucket_by_layer, ts_dt
            )
            known_vehicle = raw_req.get("vehicle_type") in self.router.vehicle_specs
            logits = raw_req.get("risk_logits", [2.5, 0.2, -0.4, -1.0])
            ood = self.breaker_gate.assess_request_ood(
                request_id=routed.request_id,
                risk_logits=logits,
                payload_ratio=routed.payload_ratio,
                volume_ratio=routed.volume_ratio,
                crush_pressure_ratio=routed.crush_pressure_ratio,
                config_hash=state.config_hash,
                known_vehicle=known_vehicle,
            )
            effective_mode = (
                "BASELINE_CONSERVATIVE"
                if (ood.is_ood or self.breaker_gate.state == "OPEN")
                else "EXPERIMENT_ACTIVE"
            )
            item_record = {
                "routing": routed.to_dict(),
                "arbitration": arb.to_dict(),
                "ood_assessment": ood.to_dict(),
                "effective_mode": effective_mode,
            }
            assignments.append(item_record)
            self.ledger.append_event(
                event_type="AB_ASSIGN",
                config_hash=state.config_hash,
                payload={
                    "request_id": routed.request_id,
                    "unit_key": routed.unit_key,
                    "effective_mode": effective_mode,
                    "is_ood": ood.is_ood,
                    "selected_layers": {
                        lid: sel["variant_id"] for lid, sel in arb.selected_by_layer.items()
                    },
                },
            )

        return {
            "version": state.version,
            "config_hash": state.config_hash,
            "breaker_state": self.breaker_gate.state,
            "count": len(assignments),
            "assignments": assignments,
        }

    def evaluate_guardrail(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Run SRM chi-square, Welford claim stats, OOD risk, and breaker transition."""
        if not isinstance(payload, dict):
            raise ValueError("guardrail payload must be a JSON object")

        state = self.registry.get_state()
        srm_result = None
        if "srm_observation" in payload:
            srm_obs = payload["srm_observation"]
            srm_result = self.srm_monitor.check_srm(
                expected_bps=srm_obs["expected_bps"],
                observed_counts=srm_obs["observed_counts"],
            )

        claim_series = payload.get("claim_series") or payload.get("claim_series_offset_stress")
        claim_stats = None
        if claim_series is not None:
            claim_stats = self.srm_monitor.summarize_series(claim_series, metric_name="claim_rate")

        crush_series = payload.get("crush_series")
        crush_stats = None
        if crush_series is not None:
            crush_stats = self.srm_monitor.summarize_series(crush_series, metric_name="crush_rate")

        observed_claim_rate = payload.get("observed_claim_rate")
        if observed_claim_rate is None and claim_stats is not None:
            observed_claim_rate = claim_stats.latest_value
        if observed_claim_rate is None:
            raise ValueError("observed_claim_rate or claim_series is required")

        observed_crush_rate = payload.get("observed_crush_rate")
        if observed_crush_rate is None and crush_stats is not None:
            observed_crush_rate = crush_stats.latest_value
        if observed_crush_rate is None:
            observed_crush_rate = 0.0

        claim_z = (
            float(payload["claim_z_score"])
            if "claim_z_score" in payload
            else (claim_stats.latest_z_score if claim_stats is not None else 0.0)
        )

        decision = self.breaker_gate.evaluate_guardrail(
            config_hash=state.config_hash,
            observed_claim_rate=float(observed_claim_rate),
            observed_crush_rate=float(observed_crush_rate),
            claim_z_score=claim_z,
            is_srm=bool(srm_result.is_srm) if srm_result is not None else False,
        )

        ood_checks: list[dict[str, Any]] = []
        for event in payload.get("extreme_risk_events") or []:
            routed = self.router.route_single(event, {})
            known_vehicle = event.get("vehicle_type") in self.router.vehicle_specs
            ood = self.breaker_gate.assess_request_ood(
                request_id=routed.request_id,
                risk_logits=event.get("risk_logits", [0.0, 0.0]),
                payload_ratio=routed.payload_ratio,
                volume_ratio=routed.volume_ratio,
                crush_pressure_ratio=routed.crush_pressure_ratio,
                config_hash=state.config_hash,
                known_vehicle=known_vehicle,
            )
            ood_checks.append(ood.to_dict())

        auto_trip_receipt = None
        if decision.should_trip and payload.get("auto_trip", False):
            receipt = self.registry.trip_and_isolate(
                expected_version=state.version,
                reason=";".join(decision.trigger_reasons),
                metrics=decision.to_dict(),
            )
            auto_trip_receipt = receipt.to_dict()

        receipt_guardrail = None
        if payload.get("claim_receipts") is not None or payload.get("receipt_guard") is not None:
            receipt_payload = dict(payload.get("receipt_guard") or {})
            receipt_payload.setdefault(
                "receipts",
                payload.get("claim_receipts")
                if payload.get("claim_receipts") is not None
                else payload.get("receipts"),
            )
            receipt_payload.setdefault("auto_trip", bool(payload.get("auto_trip", False)))
            receipt_guardrail = self.evaluate_receipt_guardrail(receipt_payload)

        return {
            "version": state.version,
            "config_hash": state.config_hash,
            "srm": None if srm_result is None else srm_result.to_dict(),
            "claim_stats": None if claim_stats is None else claim_stats.to_dict(),
            "crush_stats": None if crush_stats is None else crush_stats.to_dict(),
            "breaker_decision": decision.to_dict(),
            "ood_checks": ood_checks,
            "auto_trip_receipt": auto_trip_receipt,
            "receipt_guardrail": receipt_guardrail,
        }

    def trip_breaker(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("trip payload must be a JSON object")
        if "expected_version" not in payload:
            raise ValueError("expected_version is required")
        expected_version = int(payload["expected_version"])
        reason = str(payload.get("reason", "manual-or-guardrail-trip")).strip()
        if not reason:
            raise ValueError("reason must not be empty")
        receipt = self.registry.trip_and_isolate(
            expected_version=expected_version,
            reason=reason,
            metrics=dict(payload.get("metrics") or {}),
            target_layer_id=payload.get("target_layer_id"),
        )
        return receipt.to_dict()

    def publish_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("publish payload must be a JSON object")
        if "expected_version" not in payload or "layers" not in payload:
            raise ValueError("expected_version and layers are required")
        receipt = self.registry.publish_config(
            expected_version=int(payload["expected_version"]),
            layers=payload["layers"],
            reason=str(payload.get("reason", "api-publish")),
            guardrail_policy=payload.get("guardrail_policy"),
            reject_overlaps=bool(payload.get("reject_overlaps", True)),
        )
        return receipt.to_dict()

    def rollback_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("rollback payload must be a JSON object")
        if "expected_version" not in payload:
            raise ValueError("expected_version is required")
        target_ver = payload.get("target_version")
        receipt = self.registry.rollback_version(
            expected_version=int(payload["expected_version"]),
            target_version=None if target_ver is None else int(target_ver),
            reason=str(payload.get("reason", "api-rollback")),
        )
        return receipt.to_dict()

    def evaluate_uplift(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("uplift payload must be a JSON object")
        buckets = payload.get("buckets") or payload.get("bucket_eval_cases")
        if not isinstance(buckets, dict) or not buckets:
            raise ValueError("buckets dictionary is required")
        control_key = str(payload.get("control_key", "control"))
        report = self.uplift_eval.evaluate_buckets(buckets, control_key=control_key)

        probe_out = None
        if "ood_probe_requests" in payload and "requests" in payload:
            state = self.registry.get_state()
            probe_report = self.oos_probe.run_full_probe(
                raw_requests=payload["requests"],
                raw_layers=state.layers,
                ood_cases=payload["ood_probe_requests"],
                raw_buckets=buckets,
                config_hash=state.config_hash,
            )
            probe_out = probe_report.to_dict()

        return {
            "uplift_report": report.to_dict(),
            "offline_probe": probe_out,
        }

    def get_ledger_chain(self, export_path: str | Path | None = None) -> dict[str, Any]:
        state = self.registry.get_state()
        summary = self.ledger.summarize(state.config_hash)
        entries = self.ledger.list_entries()
        exported = None
        if export_path is not None:
            exported = str(self.ledger.export_atomic_json(export_path, config_hash=state.config_hash))
        return {
            "summary": summary.to_dict(),
            "entries": [e.to_dict() for e in entries],
            "exported_path": exported,
        }

    # ------------------------------------------------- claim receipt guardrail

    @staticmethod
    def _receipt_document(payload: dict[str, Any]) -> Any:
        """Extract the receipt document from a guardrail request payload."""
        if "receipts" in payload:
            return payload["receipts"]
        if "claims" in payload:
            return payload["claims"]
        return payload

    def ingest_claim_receipts(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Validate and exactly-once ingest dedicated-line claim receipts."""
        if not isinstance(payload, dict):
            raise ValueError("receipt payload must be a JSON object")
        document = self._receipt_document(payload)
        batch = self.receipt_guard.ingest_document(document)
        return {
            "ingest": batch.to_dict(),
            "admission": self.receipt_guard.admission_snapshot(),
        }

    def verify_receipt_chain(self) -> dict[str, Any]:
        """Stream-verify the receipt hash chain and propagate tamper taint to verdicts."""
        result = self.receipt_guard.verify_chain()
        return result.to_dict()

    def get_receipt_chain(self, limit: int | None = None, verify: bool = False) -> dict[str, Any]:
        """Return receipt chain entries plus operational snapshot (verify on demand)."""
        chain_verification = None
        if verify:
            chain_verification = self.receipt_guard.verify_chain().to_dict()
        else:
            chain_verification = self.receipt_guard.last_chain_verification()
        return {
            "entries": self.receipt_guard.list_receipt_entries(limit=limit),
            "verification": chain_verification,
            "snapshot": self.receipt_guard.stats_snapshot(),
        }

    def adjudicate_claim_receipts(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Adjudicate the current receipt ledger without ingesting new receipts."""
        if not isinstance(payload, dict):
            raise ValueError("adjudication payload must be a JSON object")
        if payload.get("verify_first"):
            self.receipt_guard.verify_chain()
        verdict = self.receipt_guard.adjudicate(
            scope=str(payload.get("scope", "ALL")),
            expected_bps=payload.get("expected_bps"),
            alpha=payload.get("alpha"),
            min_samples=payload.get("min_samples"),
            mode=str(payload.get("mode", "auto")),
        )
        return {
            "verdict": verdict.to_dict(),
            "admission": self.receipt_guard.admission_snapshot(),
        }

    def evaluate_receipt_guardrail(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Full receipt pipeline: ingest (optional) -> verify -> evidenced verdict -> breaker gating."""
        if not isinstance(payload, dict):
            raise ValueError("receipt guardrail payload must be a JSON object")

        ingest_out = None
        has_receipts = (
            isinstance(payload.get("receipts"), list)
            or isinstance(payload.get("claims"), list)
            or "claim_id" in payload
            or "claim_no" in payload
        )
        if has_receipts:
            batch = self.receipt_guard.ingest_document(self._receipt_document(payload))
            ingest_out = batch.to_dict()

        chain_out = None
        if payload.get("verify_first"):
            chain_out = self.receipt_guard.verify_chain().to_dict()

        verdict = self.receipt_guard.adjudicate(
            scope=str(payload.get("scope", "ALL")),
            expected_bps=payload.get("expected_bps"),
            alpha=payload.get("alpha"),
            min_samples=payload.get("min_samples"),
            mode=str(payload.get("mode", "auto")),
        )

        state = self.registry.get_state()
        breaker_out = self.receipt_guard.apply_to_breaker(
            verdict,
            registry=self.registry,
            auto_trip=bool(payload.get("auto_trip", False)),
            expected_version=state.version,
            observed_claim_rate=payload.get("observed_claim_rate"),
            observed_crush_rate=float(payload.get("observed_crush_rate", 0.0)),
            claim_z_score=float(payload.get("claim_z_score", 0.0)),
        )

        return {
            "version": state.version,
            "config_hash": state.config_hash,
            "breaker_state": self.breaker_gate.state,
            "ingest": ingest_out,
            "chain": chain_out,
            "verdict": verdict.to_dict(),
            "breaker_action": breaker_out,
            "admission": self.receipt_guard.admission_snapshot(),
        }


__all__ = [
    "InvalidBreakerInputError",
    "PalletLoadABCoordinator",
    "StaleConfigVersionError",
    "VersionNotFoundError",
]
