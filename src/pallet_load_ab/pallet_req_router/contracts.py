"""Data contracts for LTL pallet load requests and deterministic routing outputs."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


FRAGILITY_GRADES: frozenset[str] = frozenset({"LOW", "MEDIUM", "HIGH", "ULTRA"})

FRAGILITY_SEVERITY: dict[str, float] = {
    "LOW": 0.2,
    "MEDIUM": 0.5,
    "HIGH": 0.8,
    "ULTRA": 1.0,
}


class InvalidPalletRequestError(ValueError):
    """Raised when an incoming pallet load request fails schema or domain validation."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(f"{code}: {message}")


@dataclass(frozen=True)
class VehicleSpec:
    """Standard LTL linehaul truck compartment geometry and payload ceiling."""

    vehicle_type: str
    inner_length_cm: int
    inner_width_cm: int
    inner_height_cm: int
    max_payload_kg: float
    volume_m3: float


DEFAULT_VEHICLE_SPECS: dict[str, VehicleSpec] = {
    "9.6m_box": VehicleSpec("9.6m_box", 960, 235, 240, 18000.0, 54.144),
    "13.5m_semi": VehicleSpec("13.5m_semi", 1350, 240, 250, 32000.0, 81.0),
    "17.5m_flat": VehicleSpec("17.5m_flat", 1750, 280, 260, 35000.0, 127.4),
}


@dataclass(frozen=True)
class PalletLoadRequest:
    """Normalized LTL pallet load recommendation request."""

    request_id: str
    unit_key: str
    weight_kg: float
    volume_m3: float
    fragility_grade: str
    crush_limit_kg: float
    origin_hub: str
    dest_hub: str
    vehicle_type: str
    request_ts_utc: datetime
    risk_logits: tuple[float, ...]
    is_padding: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def density_kg_m3(self) -> float:
        return self.weight_kg / self.volume_m3 if self.volume_m3 > 0 else 0.0

    @property
    def fragility_factor(self) -> float:
        return FRAGILITY_SEVERITY[self.fragility_grade]

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "unit_key": self.unit_key,
            "weight_kg": self.weight_kg,
            "volume_m3": self.volume_m3,
            "fragility_grade": self.fragility_grade,
            "crush_limit_kg": self.crush_limit_kg,
            "origin_hub": self.origin_hub,
            "dest_hub": self.dest_hub,
            "vehicle_type": self.vehicle_type,
            "request_ts_utc": self.request_ts_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "risk_logits": list(self.risk_logits),
            "is_padding": self.is_padding,
        }


@dataclass(frozen=True)
class RoutedRequestResult:
    """Deterministic per-layer bucket assignment and physical feature summary for a request."""

    request_id: str
    unit_key: str
    request_ts_utc: str
    status: str
    is_padding: bool
    bucket_by_layer: dict[str, int]
    hash_tokens: dict[str, str]
    payload_ratio: float
    volume_ratio: float
    crush_pressure_ratio: float
    density_kg_m3: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "unit_key": self.unit_key,
            "request_ts_utc": self.request_ts_utc,
            "status": self.status,
            "is_padding": self.is_padding,
            "bucket_by_layer": dict(self.bucket_by_layer),
            "hash_tokens": dict(self.hash_tokens),
            "payload_ratio": round(self.payload_ratio, 6),
            "volume_ratio": round(self.volume_ratio, 6),
            "crush_pressure_ratio": round(self.crush_pressure_ratio, 6),
            "density_kg_m3": round(self.density_kg_m3, 4),
        }
