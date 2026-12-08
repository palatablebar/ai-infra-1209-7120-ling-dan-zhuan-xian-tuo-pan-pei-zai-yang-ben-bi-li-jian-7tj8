"""SQLite WAL persistence layer with BEGIN IMMEDIATE optimistic version locking."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class StaleConfigVersionError(RuntimeError):
    """Raised when an optimistic write specifies an outdated active version."""

    def __init__(self, expected_version: int, actual_version: int) -> None:
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"stale config version: expected={expected_version}, active={actual_version}"
        )


class VersionNotFoundError(KeyError):
    """Raised when a requested config version does not exist."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class PalletWalDB:
    """Thread-safe SQLite WAL store for experiment configs, breaker events, and ledger entries."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS exp_config_versions (
                    version INTEGER PRIMARY KEY,
                    config_hash TEXT NOT NULL,
                    status TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    source_version INTEGER,
                    created_at_utc TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS exp_breaker_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version INTEGER NOT NULL,
                    prev_state TEXT NOT NULL,
                    next_state TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    metrics_json TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS exp_cache_invalidations (
                    inv_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    version INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    target_modules TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ab_ledger_entries (
                    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL
                )
                """
            )

    def seed_if_empty(
        self,
        payload: dict[str, Any],
        config_hash: str,
        reason: str = "initial-seed",
        version: int = 1,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT version, config_hash, status, payload_json, reason, source_version, created_at_utc "
                    "FROM exp_config_versions WHERE is_active = 1 LIMIT 1"
                ).fetchone()
                if row is not None:
                    conn.execute("COMMIT")
                    return self._row_to_version_dict(row)
                now = utc_now_iso()
                conn.execute(
                    """
                    INSERT INTO exp_config_versions
                        (version, config_hash, status, payload_json, reason, source_version, created_at_utc, is_active)
                    VALUES (?, ?, 'ACTIVE', ?, ?, NULL, ?, 1)
                    """,
                    (version, config_hash, json.dumps(payload, sort_keys=True, ensure_ascii=False), reason, now),
                )
                conn.execute("COMMIT")
                created = conn.execute(
                    "SELECT version, config_hash, status, payload_json, reason, source_version, created_at_utc "
                    "FROM exp_config_versions WHERE version = ?",
                    (version,),
                ).fetchone()
                return self._row_to_version_dict(created)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def get_active_config(self) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT version, config_hash, status, payload_json, reason, source_version, created_at_utc "
                "FROM exp_config_versions WHERE is_active = 1 LIMIT 1"
            ).fetchone()
            return self._row_to_version_dict(row) if row is not None else None

    def get_version(self, version: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT version, config_hash, status, payload_json, reason, source_version, created_at_utc "
                "FROM exp_config_versions WHERE version = ?",
                (version,),
            ).fetchone()
            return self._row_to_version_dict(row) if row is not None else None

    def list_versions(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT version, config_hash, status, payload_json, reason, source_version, created_at_utc, is_active "
                "FROM exp_config_versions ORDER BY version ASC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for row in rows:
                item = self._row_to_version_dict(row)
                item["is_active"] = bool(row["is_active"])
                out.append(item)
            return out

    def publish_version_optimistic(
        self,
        expected_version: int,
        payload: dict[str, Any],
        config_hash: str,
        reason: str,
        status: str = "ACTIVE",
        target_modules: tuple[str, ...] = (
            "stack_ortho_matrix",
            "damage_breaker_gate",
            "ltl_ab_ledger",
        ),
        source_version: int | None = None,
    ) -> dict[str, Any]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                active = conn.execute(
                    "SELECT version FROM exp_config_versions WHERE is_active = 1 LIMIT 1"
                ).fetchone()
                actual_version = int(active["version"]) if active is not None else 0
                if actual_version != expected_version:
                    raise StaleConfigVersionError(expected_version, actual_version)

                max_row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_ver FROM exp_config_versions"
                ).fetchone()
                next_version = int(max_row["max_ver"]) + 1
                now = utc_now_iso()

                conn.execute("UPDATE exp_config_versions SET is_active = 0 WHERE is_active = 1")
                conn.execute(
                    """
                    INSERT INTO exp_config_versions
                        (version, config_hash, status, payload_json, reason, source_version, created_at_utc, is_active)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        next_version,
                        config_hash,
                        status,
                        json.dumps(payload, sort_keys=True, ensure_ascii=False),
                        reason,
                        source_version,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO exp_cache_invalidations (version, config_hash, target_modules, created_at_utc)
                    VALUES (?, ?, ?, ?)
                    """,
                    (next_version, config_hash, ",".join(target_modules), now),
                )
                conn.execute("COMMIT")
                row = conn.execute(
                    "SELECT version, config_hash, status, payload_json, reason, source_version, created_at_utc "
                    "FROM exp_config_versions WHERE version = ?",
                    (next_version,),
                ).fetchone()
                return self._row_to_version_dict(row)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def record_breaker_trip_optimistic(
        self,
        expected_version: int,
        prev_state: str,
        next_state: str,
        reason: str,
        metrics: dict[str, Any],
        new_payload: dict[str, Any],
        new_config_hash: str,
        target_modules: tuple[str, ...] = (
            "stack_ortho_matrix",
            "damage_breaker_gate",
            "ltl_ab_ledger",
        ),
    ) -> dict[str, Any]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                active = conn.execute(
                    "SELECT version FROM exp_config_versions WHERE is_active = 1 LIMIT 1"
                ).fetchone()
                actual_version = int(active["version"]) if active is not None else 0
                if actual_version != expected_version:
                    raise StaleConfigVersionError(expected_version, actual_version)

                max_row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) AS max_ver FROM exp_config_versions"
                ).fetchone()
                next_version = int(max_row["max_ver"]) + 1
                now = utc_now_iso()

                conn.execute("UPDATE exp_config_versions SET is_active = 0 WHERE is_active = 1")
                conn.execute(
                    """
                    INSERT INTO exp_config_versions
                        (version, config_hash, status, payload_json, reason, source_version, created_at_utc, is_active)
                    VALUES (?, ?, 'TRIPPED', ?, ?, ?, ?, 1)
                    """,
                    (
                        next_version,
                        new_config_hash,
                        json.dumps(new_payload, sort_keys=True, ensure_ascii=False),
                        reason,
                        expected_version,
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO exp_breaker_events
                        (version, prev_state, next_state, reason, metrics_json, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        next_version,
                        prev_state,
                        next_state,
                        reason,
                        json.dumps(metrics, sort_keys=True, ensure_ascii=False),
                        now,
                    ),
                )
                conn.execute(
                    """
                    INSERT INTO exp_cache_invalidations (version, config_hash, target_modules, created_at_utc)
                    VALUES (?, ?, ?, ?)
                    """,
                    (next_version, new_config_hash, ",".join(target_modules), now),
                )
                conn.execute("COMMIT")
                row = conn.execute(
                    "SELECT version, config_hash, status, payload_json, reason, source_version, created_at_utc "
                    "FROM exp_config_versions WHERE version = ?",
                    (next_version,),
                ).fetchone()
                return self._row_to_version_dict(row)
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def append_ledger_entry(
        self,
        event_type: str,
        config_hash: str,
        payload: dict[str, Any],
        prev_hash: str,
        entry_hash: str,
        created_at_utc: str | None = None,
    ) -> dict[str, Any]:
        ts = created_at_utc or utc_now_iso()
        payload_str = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO ab_ledger_entries
                        (event_type, config_hash, payload_json, prev_hash, entry_hash, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (event_type, config_hash, payload_str, prev_hash, entry_hash, ts),
                )
                seq_id = int(cur.lastrowid)
                conn.execute("COMMIT")
                return {
                    "seq_id": seq_id,
                    "event_type": event_type,
                    "config_hash": config_hash,
                    "payload": payload,
                    "prev_hash": prev_hash,
                    "entry_hash": entry_hash,
                    "created_at_utc": ts,
                }
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def fetch_ledger_entries(self, limit: int | None = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT seq_id, event_type, config_hash, payload_json, prev_hash, entry_hash, created_at_utc "
            "FROM ab_ledger_entries ORDER BY seq_id ASC"
        )
        params: tuple[Any, ...] = ()
        if limit is not None and limit > 0:
            sql += " LIMIT ?"
            params = (limit,)
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [
                {
                    "seq_id": int(r["seq_id"]),
                    "event_type": str(r["event_type"]),
                    "config_hash": str(r["config_hash"]),
                    "payload": json.loads(str(r["payload_json"])),
                    "prev_hash": str(r["prev_hash"]),
                    "entry_hash": str(r["entry_hash"]),
                    "created_at_utc": str(r["created_at_utc"]),
                }
                for r in rows
            ]

    def list_breaker_events(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT event_id, version, prev_state, next_state, reason, metrics_json, created_at_utc "
                "FROM exp_breaker_events ORDER BY event_id ASC"
            ).fetchall()
            return [
                {
                    "event_id": int(r["event_id"]),
                    "version": int(r["version"]),
                    "prev_state": str(r["prev_state"]),
                    "next_state": str(r["next_state"]),
                    "reason": str(r["reason"]),
                    "metrics": json.loads(str(r["metrics_json"])),
                    "created_at_utc": str(r["created_at_utc"]),
                }
                for r in rows
            ]

    def list_invalidation_logs(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT inv_id, version, config_hash, target_modules, created_at_utc "
                "FROM exp_cache_invalidations ORDER BY inv_id ASC"
            ).fetchall()
            return [
                {
                    "inv_id": int(r["inv_id"]),
                    "version": int(r["version"]),
                    "config_hash": str(r["config_hash"]),
                    "target_modules": str(r["target_modules"]).split(","),
                    "created_at_utc": str(r["created_at_utc"]),
                }
                for r in rows
            ]

    @staticmethod
    def _row_to_version_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "version": int(row["version"]),
            "config_hash": str(row["config_hash"]),
            "status": str(row["status"]),
            "payload": json.loads(str(row["payload_json"])),
            "reason": str(row["reason"]),
            "source_version": row["source_version"],
            "created_at_utc": str(row["created_at_utc"]),
        }
