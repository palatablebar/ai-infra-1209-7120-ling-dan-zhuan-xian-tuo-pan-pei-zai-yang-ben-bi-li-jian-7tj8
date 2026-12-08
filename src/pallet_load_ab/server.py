"""Standard-library ThreadingHTTPServer JSON API for pallet_load_ab."""

from __future__ import annotations

import argparse
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from pallet_load_ab.ab_coordinator import (
    InvalidBreakerInputError,
    PalletLoadABCoordinator,
    StaleConfigVersionError,
    VersionNotFoundError,
)
from pallet_load_ab.freight_uplift_eval.contracts import InvalidUpliftInputError
from pallet_load_ab.pallet_exp_registry.contracts import InvalidRegistryPayloadError
from pallet_load_ab.pallet_req_router.contracts import InvalidPalletRequestError
from pallet_load_ab.srm_claim_monitor.contracts import InvalidMonitorInputError
from pallet_load_ab.stack_ortho_matrix.contracts import (
    InvalidExperimentMatrixError,
    WindowOverlapError,
)

ROUTE_MANIFEST: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness & active experiment config metadata"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP API routes"},
    {"method": "POST", "path": "/api/ab/assign", "summary": "Deterministic orthogonal A/B assignment"},
    {"method": "POST", "path": "/api/ab/guardrail", "summary": "SRM, Welford claim stats & OOD breaker evaluation"},
    {"method": "POST", "path": "/api/ab/trip", "summary": "Trip breaker and isolate treatment traffic"},
    {"method": "GET", "path": "/api/exp/state", "summary": "Active version, config_hash & cache bindings"},
    {"method": "POST", "path": "/api/exp/publish", "summary": "Publish new experiment config with optimistic lock"},
    {"method": "POST", "path": "/api/exp/rollback", "summary": "Rollback experiment config version"},
    {"method": "POST", "path": "/api/eval/uplift", "summary": "Evaluate bucket uplift & empty/zero-claim guardrails"},
    {"method": "GET", "path": "/api/ledger/chain", "summary": "Fetch SHA-256 hash-chained audit ledger"},
    {"method": "POST", "path": "/api/ab/receipts/ingest", "summary": "Exactly-once ingest dedicated-line claim receipts"},
    {"method": "POST", "path": "/api/ab/receipts/adjudicate", "summary": "Adjudicate evidence-backed receipt imbalance verdict"},
    {"method": "POST", "path": "/api/ab/receipts", "summary": "Receipt ingest, verification, verdict and breaker gating"},
    {"method": "GET", "path": "/api/ledger/receipt-chain", "summary": "Fetch hash-chained claim receipt ledger and snapshot"},
    {"method": "POST", "path": "/api/ledger/receipt-verify", "summary": "Verify receipt hash chain and propagate tamper taint"},
]


def make_handler(coordinator: PalletLoadABCoordinator) -> type[BaseHTTPRequestHandler]:
    """Create a request handler bound to the shared coordinator instance."""

    class PalletABHandler(BaseHTTPRequestHandler):
        server_version = "PalletLoadAB/0.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json_body(self) -> dict[str, Any]:
            length_raw = self.headers.get("Content-Length", "0")
            try:
                length = int(length_raw)
            except ValueError as exc:
                raise ValueError("invalid Content-Length header") from exc
            if length <= 0:
                raise ValueError("empty JSON request body")
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ValueError(f"malformed JSON body: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object")
            return parsed

        def do_GET(self) -> None:
            path = urlparse(self.path).path
            if path == "/healthz":
                state = coordinator.registry.get_state()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "pallet_load_ab",
                        "active_version": state.version,
                        "config_hash": state.config_hash,
                        "breaker_state": coordinator.breaker_gate.state,
                    },
                )
                return
            if path == "/routes":
                self._send_json(
                    HTTPStatus.OK,
                    {"service": "pallet_load_ab", "routes": ROUTE_MANIFEST},
                )
                return
            if path == "/api/exp/state":
                self._send_json(HTTPStatus.OK, coordinator.get_state())
                return
            if path == "/api/ledger/chain":
                self._send_json(HTTPStatus.OK, coordinator.get_ledger_chain())
                return
            if path == "/api/ledger/receipt-chain":
                parsed = urlparse(self.path)
                limit = None
                if parsed.query:
                    from urllib.parse import parse_qs

                    qs = parse_qs(parsed.query)
                    if "limit" in qs and qs["limit"][0].isdigit():
                        limit = int(qs["limit"][0])
                self._send_json(HTTPStatus.OK, coordinator.get_receipt_chain(limit=limit))
                return
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": f"route not found: {path}", "code": "NOT_FOUND"},
            )

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            try:
                body = self._read_json_body()
                if path == "/api/ab/assign":
                    self._send_json(HTTPStatus.OK, coordinator.assign_requests(body))
                    return
                if path == "/api/ab/guardrail":
                    self._send_json(HTTPStatus.OK, coordinator.evaluate_guardrail(body))
                    return
                if path == "/api/ab/trip":
                    self._send_json(HTTPStatus.OK, coordinator.trip_breaker(body))
                    return
                if path == "/api/exp/publish":
                    self._send_json(HTTPStatus.OK, coordinator.publish_config(body))
                    return
                if path == "/api/exp/rollback":
                    self._send_json(HTTPStatus.OK, coordinator.rollback_config(body))
                    return
                if path == "/api/eval/uplift":
                    self._send_json(HTTPStatus.OK, coordinator.evaluate_uplift(body))
                    return
                if path == "/api/ab/receipts/ingest":
                    self._send_json(HTTPStatus.OK, coordinator.ingest_claim_receipts(body))
                    return
                if path == "/api/ab/receipts/adjudicate":
                    self._send_json(HTTPStatus.OK, coordinator.adjudicate_claim_receipts(body))
                    return
                if path == "/api/ab/receipts":
                    self._send_json(HTTPStatus.OK, coordinator.evaluate_receipt_guardrail(body))
                    return
                if path == "/api/ledger/receipt-verify":
                    self._send_json(HTTPStatus.OK, coordinator.verify_receipt_chain())
                    return
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"error": f"route not found: {path}", "code": "NOT_FOUND"},
                )
            except StaleConfigVersionError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": str(exc),
                        "code": "STALE_VERSION",
                        "expected_version": exc.expected_version,
                        "active_version": exc.actual_version,
                    },
                )
            except WindowOverlapError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": str(exc), "code": "WINDOW_OVERLAP", "conflicts": exc.conflicts},
                )
            except (
                InvalidPalletRequestError,
                InvalidExperimentMatrixError,
                InvalidMonitorInputError,
                InvalidBreakerInputError,
                InvalidUpliftInputError,
                InvalidRegistryPayloadError,
                VersionNotFoundError,
                KeyError,
                TypeError,
                ValueError,
            ) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": str(exc), "code": getattr(exc, "code", "INVALID_REQUEST")},
                )

    return PalletABHandler


def create_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    db_path: str | None = None,
) -> ThreadingHTTPServer:
    coordinator = PalletLoadABCoordinator(db_path=db_path)
    return ThreadingHTTPServer((host, port), make_handler(coordinator))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="pallet_load_ab HTTP JSON server")
    parser.add_argument("--host", default=os.environ.get("PALLET_AB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PALLET_AB_PORT", "8000")))
    parser.add_argument("--db", default=None, help="Optional SQLite WAL database path")
    args = parser.parse_args(argv)

    server = create_server(host=args.host, port=args.port, db_path=args.db)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
