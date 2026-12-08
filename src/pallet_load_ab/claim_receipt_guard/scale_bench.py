"""Scale benchmark for the claim-receipt guardrail.

Demonstrates the scale invariant from the task contract: when the receipt ledger
grows tenfold (``ledger_large / ledger_small == 10``) under the *same* ingest
load, both p99 tail latency and peak resident memory grow by at most 2x.

Usage::

    PYTHONPATH=src python3 -m pallet_load_ab.claim_receipt_guard.scale_bench compare
    PYTHONPATH=src python3 -m pallet_load_ab.claim_receipt_guard.scale_bench run \
        --ledger-size 10000 --load 500 --db /tmp/receipt_bench.sqlite3
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from pallet_load_ab.claim_receipt_guard.service import ClaimReceiptGuardService

SRC_DIR = Path(__file__).resolve().parents[2]  # .../src
PROJECT_ROOT = Path(__file__).resolve().parents[3]  # .../workspace


def _percentile(sorted_values: list[float], percentile: float) -> float:
    if not sorted_values:
        return 0.0
    ordered = sorted(sorted_values)
    rank = max(1, min(len(ordered), int(round(percentile * len(ordered) + 1e-9))))
    return ordered[rank - 1]


def _make_receipt(seq: int, *, prefix: str) -> dict[str, Any]:
    buckets = ("control_heuristic", "treat_3d_pack_milp", "treat_layer_dp_v2")
    lines = ("LINE-JINGHU-01", "LINE-HUGAN-02", "LINE-JINGGUANG-03")
    return {
        "claim_id": f"{prefix}-{seq:09d}",
        "receipt_id": f"RCV-{prefix}-{seq:09d}",
        "line_id": lines[seq % len(lines)],
        "bucket": buckets[seq % len(buckets)],
        "experiment_id": "exp_stack_algo",
        "variant_id": buckets[seq % len(buckets)],
        "is_claim": (seq % 7 != 0),
        "claim_amount": round(120.0 + (seq % 97) * 13.5, 2),
        "occurred_at_utc": "2026-12-08T08:00:00Z",
        "received_at_utc": "2026-12-08T08:05:00Z",
        "source": "dedicated-line-receipt-gateway",
    }


def run_benchmark(ledger_size: int, load: int, db_path: str | Path | None = None) -> dict[str, Any]:
    """Seed a ledger of ``ledger_size`` rows, then time a fixed ``load`` ingests."""
    own_db = db_path is None
    if own_db:
        tmp = tempfile.TemporaryDirectory(prefix="receipt-bench-")
        db_path = Path(tmp.name) / "receipt_bench.sqlite3"
    try:
        guard = ClaimReceiptGuardService(db_path=db_path)
        try:
            # Seed the pre-existing ledger at the requested scale.
            for i in range(int(ledger_size)):
                guard.ingest(_make_receipt(i, prefix="SEED"))

            # Warm up caches / connections outside the measured load.
            for i in range(20):
                guard.ingest(_make_receipt(10_000_000 + i, prefix="WARM"))

            latencies_ms: list[float] = []
            start_all = time.perf_counter()
            for i in range(int(load)):
                receipt = _make_receipt(20_000_000 + i, prefix="LOAD")
                t0 = time.perf_counter()
                result = guard.ingest(receipt)
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                if not result.accepted:
                    raise RuntimeError(f"measured ingest was not accepted: {result.status}")
            wall_ms = (time.perf_counter() - start_all) * 1000.0

            p50 = _percentile(latencies_ms, 0.50)
            p99 = _percentile(latencies_ms, 0.99)
            p999 = _percentile(latencies_ms, 0.999)
            mean = sum(latencies_ms) / len(latencies_ms)
            peak_rss_kb = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)

            snapshot = guard.stats_snapshot()
            return {
                "ledger_size": int(ledger_size),
                "load": int(load),
                "total_rows": snapshot["total_receipts"],
                "ingest_mean_ms": round(mean, 4),
                "ingest_p50_ms": round(p50, 4),
                "ingest_p99_ms": round(p99, 4),
                "ingest_p999_ms": round(p999, 4),
                "load_wall_ms": round(wall_ms, 2),
                "peak_rss_kb": peak_rss_kb,
                "peak_rss_mb": round(peak_rss_kb / 1024.0, 2),
                "pending_count": snapshot["pending_count"],
            }
        finally:
            guard.close()
    finally:
        if own_db:
            tmp.cleanup()


def _run_child(ledger_size: int, load: int, db_path: Path) -> dict[str, Any]:
    env = dict(os.environ)
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(SRC_DIR) + (os.pathsep + existing_pythonpath if existing_pythonpath else "")
    cmd = [
        sys.executable,
        "-m",
        "pallet_load_ab.claim_receipt_guard.scale_bench",
        "run",
        "--ledger-size",
        str(ledger_size),
        "--load",
        str(load),
        "--db",
        str(db_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, cwd=str(PROJECT_ROOT))
    if proc.returncode != 0:
        raise RuntimeError(
            f"benchmark child failed for ledger_size={ledger_size}:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
        )
    stdout = proc.stdout.strip()
    start = stdout.find("{")
    end = stdout.rfind("}")
    if start >= 0 and end > start:
        stdout = stdout[start : end + 1]
    return json.loads(stdout)


def run_comparison(
    ledger_small: int = 2000,
    ledger_large: int = 20000,
    load: int = 500,
    p99_ratio_max: float = 2.0,
    rss_ratio_max: float = 2.0,
) -> dict[str, Any]:
    """Run the same load against 1x and 10x ledgers in isolated processes."""
    with tempfile.TemporaryDirectory(prefix="receipt-scale-compare-") as tmpdir:
        small = _run_child(ledger_small, load, Path(tmpdir) / "small.sqlite3")
        large = _run_child(ledger_large, load, Path(tmpdir) / "large.sqlite3")

    p99_ratio = large["ingest_p99_ms"] / max(small["ingest_p99_ms"], 1e-9)
    rss_ratio = large["peak_rss_kb"] / max(small["peak_rss_kb"], 1)
    passed = p99_ratio <= p99_ratio_max and rss_ratio <= rss_ratio_max
    return {
        "ledger_scale": ledger_large / max(ledger_small, 1),
        "same_load": load,
        "small": small,
        "large": large,
        "p99_ratio": round(p99_ratio, 4),
        "rss_ratio": round(rss_ratio, 4),
        "p99_ratio_limit": p99_ratio_max,
        "rss_ratio_limit": rss_ratio_max,
        "passed": passed,
        "invariant": "ledger x10 -> p99 tail latency and peak RSS at most x2 under same load",
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="receipt_scale_bench")
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Run one benchmark configuration")
    p_run.add_argument("--ledger-size", type=int, default=2000)
    p_run.add_argument("--load", type=int, default=500)
    p_run.add_argument("--db", default=None)

    p_cmp = sub.add_parser("compare", help="Compare 1x vs 10x ledger under identical load")
    p_cmp.add_argument("--small", type=int, default=2000)
    p_cmp.add_argument("--large", type=int, default=20000)
    p_cmp.add_argument("--load", type=int, default=500)
    p_cmp.add_argument("--p99-ratio-max", type=float, default=2.0)
    p_cmp.add_argument("--rss-ratio-max", type=float, default=2.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run":
        report = run_benchmark(args.ledger_size, args.load, args.db)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    report = run_comparison(
        ledger_small=args.small,
        ledger_large=args.large,
        load=args.load,
        p99_ratio_max=args.p99_ratio_max,
        rss_ratio_max=args.rss_ratio_max,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
