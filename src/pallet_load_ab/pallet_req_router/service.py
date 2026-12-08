"""Request normalization and deterministic SHA-256 salted bucket routing service."""

from __future__ import annotations

import hashlib
import math
from datetime import datetime, timezone
from typing import Any, Iterable

from pallet_load_ab.pallet_req_router.contracts import (
    DEFAULT_VEHICLE_SPECS,
    FRAGILITY_GRADES,
    InvalidPalletRequestError,
    PalletLoadRequest,
    RoutedRequestResult,
    VehicleSpec,
)

TOTAL_BPS = 10000


def normalize_utc_timestamp(raw_ts: str | datetime) -> datetime:
    """Normalize ISO-8601 strings (Z or +/-offset) into timezone-aware UTC datetime."""
    if isinstance(raw_ts, datetime):
        dt = raw_ts
    elif isinstance(raw_ts, str):
        text = raw_ts.strip()
        if not text:
            raise InvalidPalletRequestError("INVALID_TIMESTAMP", "request_ts_utc must not be empty")
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise InvalidPalletRequestError(
                "INVALID_TIMESTAMP", f"malformed ISO-8601 timestamp: {raw_ts}"
            ) from exc
    else:
        raise InvalidPalletRequestError("INVALID_TIMESTAMP", "timestamp must be ISO-8601 string")

    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_salt_bucket(layer_salt: str, unit_key: str, total_bps: int = TOTAL_BPS) -> tuple[int, str]:
    """Deterministically hash (layer_salt, unit_key) via SHA-256 into [0, total_bps)."""
    if not layer_salt or not layer_salt.strip():
        raise InvalidPalletRequestError("INVALID_SALT", "layer_salt must be non-empty")
    if not unit_key or not unit_key.strip():
        raise InvalidPalletRequestError("INVALID_UNIT_KEY", "unit_key must be non-empty")
    if total_bps <= 0:
        raise ValueError("total_bps must be positive")
    digest = hashlib.sha256(f"{layer_salt.strip()}:{unit_key.strip()}".encode("utf-8")).hexdigest()
    bucket = int(digest[:16], 16) % total_bps
    return bucket, digest[:16]


class PalletReqRouterService:
    """Validates LTL pallet requests and computes batch-invariant orthogonal layer buckets."""

    def __init__(self, vehicle_specs: dict[str, VehicleSpec] | None = None) -> None:
        self.vehicle_specs: dict[str, VehicleSpec] = dict(vehicle_specs or DEFAULT_VEHICLE_SPECS)

    @classmethod
    def from_policy_dict(cls, policy: dict[str, Any]) -> PalletReqRouterService:
        raw_specs = policy.get("vehicle_specs") or {}
        specs: dict[str, VehicleSpec] = {}
        for vtype, spec in raw_specs.items():
            specs[vtype] = VehicleSpec(
                vehicle_type=vtype,
                inner_length_cm=int(spec["inner_length_cm"]),
                inner_width_cm=int(spec["inner_width_cm"]),
                inner_height_cm=int(spec["inner_height_cm"]),
                max_payload_kg=float(spec["max_payload_kg"]),
                volume_m3=float(spec["volume_m3"]),
            )
        return cls(vehicle_specs=specs or None)

    def parse_request(self, raw: dict[str, Any] | PalletLoadRequest) -> PalletLoadRequest:
        if isinstance(raw, PalletLoadRequest):
            return raw
        if not isinstance(raw, dict):
            raise InvalidPalletRequestError("INVALID_PAYLOAD", "request payload must be an object")

        is_padding = bool(raw.get("is_padding", False))
        request_id = str(raw.get("request_id", "")).strip()
        if not request_id:
            raise InvalidPalletRequestError("MISSING_REQUEST_ID", "request_id is required")

        if is_padding:
            ts = normalize_utc_timestamp(raw.get("request_ts_utc", "2026-01-01T00:00:00Z"))
            return PalletLoadRequest(
                request_id=request_id,
                unit_key=str(raw.get("unit_key", "__PAD__")),
                weight_kg=0.0,
                volume_m3=0.0,
                fragility_grade="LOW",
                crush_limit_kg=1.0,
                origin_hub=str(raw.get("origin_hub", "PAD")),
                dest_hub=str(raw.get("dest_hub", "PAD")),
                vehicle_type=str(raw.get("vehicle_type", "9.6m_box")),
                request_ts_utc=ts,
                risk_logits=(0.0, 0.0),
                is_padding=True,
                metadata=dict(raw.get("metadata") or {}),
            )

        unit_key = str(raw.get("unit_key", "")).strip()
        if not unit_key:
            raise InvalidPalletRequestError("MISSING_UNIT_KEY", "unit_key is required")

        weight_kg = self._parse_positive_float(raw.get("weight_kg"), "weight_kg")
        volume_m3 = self._parse_positive_float(raw.get("volume_m3"), "volume_m3")
        crush_limit_kg = self._parse_positive_float(raw.get("crush_limit_kg"), "crush_limit_kg")

        fragility_grade = str(raw.get("fragility_grade", "")).strip().upper()
        if fragility_grade not in FRAGILITY_GRADES:
            raise InvalidPalletRequestError(
                "INVALID_FRAGILITY",
                f"fragility_grade must be one of {sorted(FRAGILITY_GRADES)}, got {fragility_grade!r}",
            )

        origin_hub = str(raw.get("origin_hub", "")).strip()
        dest_hub = str(raw.get("dest_hub", "")).strip()
        if not origin_hub or not dest_hub:
            raise InvalidPalletRequestError("MISSING_HUB", "origin_hub and dest_hub are required")

        vehicle_type = str(raw.get("vehicle_type", "")).strip()
        if not vehicle_type:
            raise InvalidPalletRequestError("MISSING_VEHICLE_TYPE", "vehicle_type is required")

        ts = normalize_utc_timestamp(raw.get("request_ts_utc", ""))

        raw_logits = raw.get("risk_logits", [2.5, 0.2, -0.4, -1.0])
        if not isinstance(raw_logits, (list, tuple)) or len(raw_logits) < 2:
            raise InvalidPalletRequestError("INVALID_LOGITS", "risk_logits must have at least 2 floats")
        logits: list[float] = []
        for idx, val in enumerate(raw_logits):
            try:
                num = float(val)
            except (TypeError, ValueError) as exc:
                raise InvalidPalletRequestError(
                    "INVALID_LOGITS", f"risk_logits[{idx}] is not numeric"
                ) from exc
            if not math.isfinite(num):
                raise InvalidPalletRequestError(
                    "NON_FINITE_LOGIT", f"risk_logits[{idx}] must be finite"
                )
            logits.append(num)

        return PalletLoadRequest(
            request_id=request_id,
            unit_key=unit_key,
            weight_kg=weight_kg,
            volume_m3=volume_m3,
            fragility_grade=fragility_grade,
            crush_limit_kg=crush_limit_kg,
            origin_hub=origin_hub,
            dest_hub=dest_hub,
            vehicle_type=vehicle_type,
            request_ts_utc=ts,
            risk_logits=tuple(logits),
            is_padding=False,
            metadata=dict(raw.get("metadata") or {}),
        )

    def route_single(
        self,
        raw_request: dict[str, Any] | PalletLoadRequest,
        layer_salts: dict[str, str],
    ) -> RoutedRequestResult:
        """Route a single pallet load request independently of any batch context."""
        req = self.parse_request(raw_request)
        if req.is_padding:
            return RoutedRequestResult(
                request_id=req.request_id,
                unit_key=req.unit_key,
                request_ts_utc=req.request_ts_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                status="PAD_ISOLATED",
                is_padding=True,
                bucket_by_layer={},
                hash_tokens={},
                payload_ratio=0.0,
                volume_ratio=0.0,
                crush_pressure_ratio=0.0,
                density_kg_m3=0.0,
            )

        buckets: dict[str, int] = {}
        tokens: dict[str, str] = {}
        for layer_id in sorted(layer_salts):
            bucket, token = compute_salt_bucket(layer_salts[layer_id], req.unit_key, TOTAL_BPS)
            buckets[layer_id] = bucket
            tokens[layer_id] = token

        spec = self.vehicle_specs.get(req.vehicle_type)
        if spec is not None:
            payload_ratio = req.weight_kg / spec.max_payload_kg
            volume_ratio = req.volume_m3 / spec.volume_m3
        else:
            # Unknown vehicle spec produces > 1.0 marker ratios for downstream envelope checks.
            payload_ratio = req.weight_kg / 10000.0
            volume_ratio = req.volume_m3 / 30.0

        crush_pressure_ratio = (req.weight_kg * req.fragility_factor) / req.crush_limit_kg

        return RoutedRequestResult(
            request_id=req.request_id,
            unit_key=req.unit_key,
            request_ts_utc=req.request_ts_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            status="ROUTED",
            is_padding=False,
            bucket_by_layer=buckets,
            hash_tokens=tokens,
            payload_ratio=payload_ratio,
            volume_ratio=volume_ratio,
            crush_pressure_ratio=crush_pressure_ratio,
            density_kg_m3=req.density_kg_m3,
        )

    def route_batch(
        self,
        raw_requests: Iterable[dict[str, Any] | PalletLoadRequest],
        layer_salts: dict[str, str],
    ) -> list[RoutedRequestResult]:
        """Route a batch while maintaining strict per-item batch invariance."""
        salts_snapshot = dict(layer_salts)
        return [self.route_single(item, salts_snapshot) for item in raw_requests]

    @staticmethod
    def _parse_positive_float(val: Any, field_name: str) -> float:
        try:
            num = float(val)
        except (TypeError, ValueError) as exc:
            raise InvalidPalletRequestError(
                "INVALID_NUMBER", f"{field_name} must be a valid number"
            ) from exc
        if not math.isfinite(num) or num <= 0.0:
            raise InvalidPalletRequestError(
                "NON_POSITIVE_VALUE", f"{field_name} must be finite and > 0"
            )
        return num
