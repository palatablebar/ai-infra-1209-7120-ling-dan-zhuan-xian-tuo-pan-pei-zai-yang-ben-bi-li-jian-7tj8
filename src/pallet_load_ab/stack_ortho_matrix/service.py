"""Orthogonal traffic allocation, UTC half-open window validation, and priority arbitration."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR
from typing import Any

from pallet_load_ab.stack_ortho_matrix.contracts import (
    ArbitrationConflict,
    ArbitrationOutcome,
    ExperimentDefinition,
    InvalidExperimentMatrixError,
    LayerMatrixEntry,
    TOTAL_BPS,
    VariantAllocation,
    WindowOverlapError,
)


def parse_utc_dt(raw_ts: str | datetime) -> datetime:
    """Parse ISO-8601 timestamp into UTC timezone-aware datetime."""
    if isinstance(raw_ts, datetime):
        return raw_ts.astimezone(timezone.utc) if raw_ts.tzinfo else raw_ts.replace(tzinfo=timezone.utc)
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        raise InvalidExperimentMatrixError("empty experiment timestamp")
    text = raw_ts.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise InvalidExperimentMatrixError(f"invalid ISO-8601 timestamp: {raw_ts}") from exc
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def intervals_overlap(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    """Strict half-open [start, end) overlap check: touching endpoints do not overlap."""
    return a_start < b_end and b_start < a_end


def allocate_bps_largest_remainder(
    raw_variants: list[dict[str, Any]],
    total_bps: int = TOTAL_BPS,
) -> tuple[VariantAllocation, ...]:
    """Allocate variant traffic slices conserving exact sum == total_bps via Hamilton method."""
    if not raw_variants:
        raise InvalidExperimentMatrixError("experiment must define at least one variant")

    weights: list[tuple[str, Decimal]] = []
    total_weight = Decimal("0")
    seen_ids: set[str] = set()
    for item in raw_variants:
        vid = str(item.get("variant_id", "")).strip()
        if not vid:
            raise InvalidExperimentMatrixError("variant_id must be non-empty")
        if vid in seen_ids:
            raise InvalidExperimentMatrixError(f"duplicate variant_id: {vid}")
        seen_ids.add(vid)
        w = Decimal(str(item.get("weight", 0)))
        if w < 0:
            raise InvalidExperimentMatrixError(f"variant {vid} has negative weight")
        weights.append((vid, w))
        total_weight += w

    if total_weight <= 0:
        raise InvalidExperimentMatrixError("sum of variant weights must be positive")

    exact_quotas: list[tuple[str, Decimal, int, Decimal]] = []
    floor_sum = 0
    for vid, w in weights:
        exact = (w / total_weight) * Decimal(total_bps)
        base_bps = int(exact.to_integral_value(rounding=ROUND_FLOOR))
        remainder = exact - Decimal(base_bps)
        exact_quotas.append((vid, w, base_bps, remainder))
        floor_sum += base_bps

    leftover = total_bps - floor_sum
    # Deterministic tie-breaking by variant_id ascending when remainders match.
    ranked_indices = sorted(
        range(len(exact_quotas)),
        key=lambda i: (-exact_quotas[i][3], exact_quotas[i][0]),
    )
    bonus = [0] * len(exact_quotas)
    for idx in ranked_indices[:leftover]:
        bonus[idx] += 1

    allocations: list[VariantAllocation] = []
    cursor = 0
    for idx, (vid, w, base_bps, _) in enumerate(exact_quotas):
        bps = base_bps + bonus[idx]
        allocations.append(
            VariantAllocation(
                variant_id=vid,
                weight=float(w),
                bps=bps,
                start_bps=cursor,
                end_bps=cursor + bps,
            )
        )
        cursor += bps

    assert cursor == total_bps, f"BPS conservation violated: {cursor} != {total_bps}"
    return tuple(allocations)


class StackOrthoMatrixService:
    """Manages compiled orthogonal layers, window overlap validation, and config_hash cache."""

    def __init__(self) -> None:
        self._compiled_cache: dict[str, tuple[LayerMatrixEntry, ...]] = {}
        self._arbitration_cache: dict[tuple[str, str], tuple[dict[str, ExperimentDefinition], tuple[ArbitrationConflict, ...]]] = {}
        self._active_config_hash: str = ""
        self._invalidation_count: int = 0
        self._cache_hits: int = 0
        self._cache_misses: int = 0

    def invalidate_cache(self, new_config_hash: str | None = None) -> None:
        """Clear compiled layer and arbitration caches on upstream config publish/rollback."""
        self._compiled_cache.clear()
        self._arbitration_cache.clear()
        if new_config_hash is not None:
            self._active_config_hash = new_config_hash
        self._invalidation_count += 1

    def cache_stats(self) -> dict[str, Any]:
        return {
            "active_config_hash": self._active_config_hash,
            "compiled_entries": len(self._compiled_cache),
            "arbitration_entries": len(self._arbitration_cache),
            "invalidation_count": self._invalidation_count,
            "cache_hits": self._cache_hits,
            "cache_misses": self._cache_misses,
        }

    def compile_layers(
        self,
        raw_layers: list[dict[str, Any]],
        config_hash: str,
        reject_overlaps: bool = False,
    ) -> tuple[tuple[LayerMatrixEntry, ...], list[dict[str, Any]]]:
        """Compile raw layer dicts, validate UTC half-open windows, and bind to config_hash."""
        if self._active_config_hash and self._active_config_hash != config_hash:
            self.invalidate_cache(config_hash)
        elif not self._active_config_hash:
            self._active_config_hash = config_hash

        if not reject_overlaps and config_hash in self._compiled_cache:
            self._cache_hits += 1
            cached = self._compiled_cache[config_hash]
            return cached, self.detect_window_overlaps(cached)

        self._cache_misses += 1
        compiled: list[LayerMatrixEntry] = []
        for raw_layer in raw_layers:
            layer_id = str(raw_layer.get("layer_id", "")).strip()
            layer_salt = str(raw_layer.get("layer_salt", "")).strip()
            if not layer_id or not layer_salt:
                raise InvalidExperimentMatrixError("layer_id and layer_salt are required")
            layer_domain = raw_layer.get("mutex_domain")
            exps: list[ExperimentDefinition] = []
            for raw_exp in raw_layer.get("experiments") or []:
                exp_id = str(raw_exp.get("exp_id", "")).strip()
                if not exp_id:
                    raise InvalidExperimentMatrixError("exp_id must be non-empty")
                start_utc = parse_utc_dt(raw_exp["start_utc"])
                end_utc = parse_utc_dt(raw_exp["end_utc"])
                if end_utc <= start_utc:
                    raise InvalidExperimentMatrixError(
                        f"experiment {exp_id} window invalid: end_utc <= start_utc"
                    )
                allocs = allocate_bps_largest_remainder(list(raw_exp.get("variants") or []))
                exps.append(
                    ExperimentDefinition(
                        exp_id=exp_id,
                        layer_id=layer_id,
                        mutex_domain=raw_exp.get("mutex_domain", layer_domain),
                        priority_rank=int(raw_exp.get("priority_rank", 0)),
                        start_utc=start_utc,
                        end_utc=end_utc,
                        status=str(raw_exp.get("status", "ACTIVE")).upper(),
                        variants=allocs,
                    )
                )
            compiled.append(
                LayerMatrixEntry(
                    layer_id=layer_id,
                    layer_salt=layer_salt,
                    mutex_domain=layer_domain,
                    experiments=tuple(exps),
                )
            )

        compiled_tuple = tuple(compiled)
        overlaps = self.detect_window_overlaps(compiled_tuple)
        if reject_overlaps and overlaps:
            raise WindowOverlapError(overlaps)

        self._compiled_cache[config_hash] = compiled_tuple
        return compiled_tuple, overlaps

    @staticmethod
    def detect_window_overlaps(layers: tuple[LayerMatrixEntry, ...]) -> list[dict[str, Any]]:
        """Detect UTC half-open [start, end) overlaps within same layer or mutex_domain."""
        active_exps: list[ExperimentDefinition] = [
            exp
            for layer in layers
            for exp in layer.experiments
            if exp.status == "ACTIVE"
        ]
        # Sort canonically so overlap report is deterministic regardless of input ordering.
        active_exps.sort(key=lambda e: (e.layer_id, e.mutex_domain or "", e.exp_id))
        conflicts: list[dict[str, Any]] = []
        for i in range(len(active_exps)):
            for j in range(i + 1, len(active_exps)):
                a = active_exps[i]
                b = active_exps[j]
                same_layer = a.layer_id == b.layer_id
                same_domain = a.mutex_domain is not None and a.mutex_domain == b.mutex_domain
                if not (same_layer or same_domain):
                    continue
                if intervals_overlap(a.start_utc, a.end_utc, b.start_utc, b.end_utc):
                    scope = "layer_and_mutex" if (same_layer and same_domain) else (
                        "layer" if same_layer else "mutex_domain"
                    )
                    conflicts.append(
                        {
                            "scope": scope,
                            "layer_ids": sorted({a.layer_id, b.layer_id}),
                            "mutex_domain": a.mutex_domain if same_domain else None,
                            "exp_a": a.exp_id,
                            "exp_b": b.exp_id,
                            "overlap_start_utc": max(a.start_utc, b.start_utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "overlap_end_utc": min(a.end_utc, b.end_utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        }
                    )
        return conflicts

    def arbitrate_for_timestamp(
        self,
        layers: tuple[LayerMatrixEntry, ...],
        config_hash: str,
        ts_utc: datetime,
    ) -> tuple[dict[str, ExperimentDefinition], tuple[ArbitrationConflict, ...], bool]:
        """Order-independent priority arbitration across layers and mutex domains."""
        ts_norm = parse_utc_dt(ts_utc)
        ts_key = ts_norm.strftime("%Y-%m-%dT%H:%M:%SZ")
        cache_key = (config_hash, ts_key)
        if config_hash == self._active_config_hash and cache_key in self._arbitration_cache:
            self._cache_hits += 1
            winners, conflicts = self._arbitration_cache[cache_key]
            return winners, conflicts, True

        self._cache_misses += 1
        active_candidates: list[ExperimentDefinition] = [
            exp
            for layer in layers
            for exp in layer.experiments
            if exp.is_active_at(ts_norm)
        ]

        # Canonical sort key guarantees complete independence from input list ordering:
        # higher priority_rank wins; ties broken deterministically by domain, layer_id, exp_id.
        def sort_key(exp: ExperimentDefinition) -> tuple[int, str, str, str]:
            return (-exp.priority_rank, exp.mutex_domain or "~", exp.layer_id, exp.exp_id)

        ordered = sorted(active_candidates, key=sort_key)

        chosen_by_layer: dict[str, ExperimentDefinition] = {}
        chosen_by_domain: dict[str, ExperimentDefinition] = {}
        suppressed_by_scope: dict[tuple[str, str], list[str]] = {}
        winner_by_scope: dict[tuple[str, str], ExperimentDefinition] = {}

        for exp in ordered:
            blocked_by_domain = exp.mutex_domain is not None and exp.mutex_domain in chosen_by_domain
            blocked_by_layer = exp.layer_id in chosen_by_layer

            if blocked_by_domain:
                dom_key = ("mutex_domain", str(exp.mutex_domain))
                winner_by_scope.setdefault(dom_key, chosen_by_domain[str(exp.mutex_domain)])
                suppressed_by_scope.setdefault(dom_key, []).append(exp.exp_id)
                continue

            if blocked_by_layer:
                lay_key = ("layer", exp.layer_id)
                winner_by_scope.setdefault(lay_key, chosen_by_layer[exp.layer_id])
                suppressed_by_scope.setdefault(lay_key, []).append(exp.exp_id)
                continue

            chosen_by_layer[exp.layer_id] = exp
            if exp.mutex_domain is not None:
                chosen_by_domain[exp.mutex_domain] = exp

        conflicts: list[ArbitrationConflict] = []
        for (scope_type, scope_key), suppressed in sorted(suppressed_by_scope.items()):
            winner = winner_by_scope[(scope_type, scope_key)]
            conflicts.append(
                ArbitrationConflict(
                    scope_type=scope_type,
                    scope_key=scope_key,
                    winner_exp_id=winner.exp_id,
                    suppressed_exp_ids=tuple(sorted(suppressed)),
                    winner_priority=winner.priority_rank,
                    reason=f"priority_rank={winner.priority_rank} supersedes lower rules in {scope_type}",
                )
            )

        conflict_tuple = tuple(conflicts)
        if config_hash == self._active_config_hash:
            self._arbitration_cache[cache_key] = (chosen_by_layer, conflict_tuple)
        return chosen_by_layer, conflict_tuple, False

    def assign_from_buckets(
        self,
        raw_layers: list[dict[str, Any]],
        config_hash: str,
        bucket_by_layer: dict[str, int],
        ts_utc: datetime,
    ) -> ArbitrationOutcome:
        """Select concrete experiment variants from precomputed deterministic layer buckets."""
        layers, _ = self.compile_layers(raw_layers, config_hash, reject_overlaps=False)
        winners, conflicts, cache_hit = self.arbitrate_for_timestamp(layers, config_hash, ts_utc)

        selected: dict[str, dict[str, Any]] = {}
        for layer_id in sorted(winners):
            exp = winners[layer_id]
            bucket_bps = bucket_by_layer.get(layer_id, 0)
            variant = exp.select_variant(bucket_bps)
            selected[layer_id] = {
                "exp_id": exp.exp_id,
                "mutex_domain": exp.mutex_domain,
                "priority_rank": exp.priority_rank,
                "bucket_bps": bucket_bps,
                "variant_id": variant.variant_id,
                "variant_bps": variant.bps,
            }

        return ArbitrationOutcome(
            config_hash=config_hash,
            cache_hit=cache_hit,
            selected_by_layer=selected,
            conflicts=conflicts,
        )

    @staticmethod
    def extract_layer_salts(raw_layers: list[dict[str, Any]]) -> dict[str, str]:
        salts: dict[str, str] = {}
        for layer in raw_layers:
            lid = str(layer.get("layer_id", "")).strip()
            salt = str(layer.get("layer_salt", "")).strip()
            if lid and salt:
                salts[lid] = salt
        return salts
