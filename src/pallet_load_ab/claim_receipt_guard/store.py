"""SQLite-backed receipt store with unique claim identity and streaming chain scans.

Scalability contract (see ``scale_bench``):

* ingestion is O(1) amortized: one unique-index lookup, one chained insert and one
  incremental per-bucket Welford upsert inside a single ``BEGIN IMMEDIATE`` txn;
* dedup state lives in the database unique index rather than an in-memory claim set,
  so memory does not grow with the ledger;
* chain verification streams rows in bounded batches instead of loading the ledger;
* per-bucket aggregates are maintained incrementally and survive restart.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any, Iterator

from pallet_load_ab.claim_receipt_guard.contracts import (
    GENESIS_RECEIPT_HASH,
    VERIFY_PENDING,
    VERIFY_TAMPERED,
    VERIFY_VERIFIED,
    ClaimReceipt,
)


class ClaimDuplicateError(Exception):
    """Raised when a claim_id already exists (unique-index race backstop)."""

    def __init__(self, existing: dict[str, Any]) -> None:
        self.existing = existing
        super().__init__(f"claim already ingested: {existing.get('claim_id')}")


def _row_to_entry(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "seq_id": int(row["seq_id"]),
        "claim_id": str(row["claim_id"]),
        "receipt_id": str(row["receipt_id"] or ""),
        "scope_key": str(row["scope_key"]),
        "bucket_key": str(row["bucket_key"]),
        "experiment_id": str(row["experiment_id"] or ""),
        "layer_id": str(row["layer_id"] or ""),
        "is_claim": bool(int(row["is_claim"])),
        "claim_amount": float(row["claim_amount"]),
        "payload": json.loads(str(row["payload_json"])),
        "prev_hash": str(row["prev_hash"]),
        "entry_hash": str(row["entry_hash"]),
        "received_at_utc": str(row["received_at_utc"]),
        "ingested_at_utc": str(row["ingested_at_utc"]),
        "verify_state": str(row["verify_state"]),
    }


class ReceiptStore:
    """Thread-safe-ish single-connection store; the guard serializes access via a lock."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = ":memory:" if db_path is None else str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # One shared connection: the guard's RLock serializes every use, and
        # check_same_thread=False allows the lock to be taken from worker threads.
        self._conn = sqlite3.connect(
            self.db_path, timeout=10.0, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA temp_store=MEMORY")
        self._conn.execute("PRAGMA cache_size=-4096")
        self._init_schema()

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self) -> None:
        try:
            self._conn.close()
        except sqlite3.Error:
            pass

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS claim_receipts (
                seq_id INTEGER PRIMARY KEY,
                claim_id TEXT NOT NULL UNIQUE,
                receipt_id TEXT NOT NULL DEFAULT '',
                scope_key TEXT NOT NULL,
                bucket_key TEXT NOT NULL,
                experiment_id TEXT NOT NULL DEFAULT '',
                layer_id TEXT NOT NULL DEFAULT '',
                is_claim INTEGER NOT NULL DEFAULT 1,
                claim_amount REAL NOT NULL DEFAULT 0.0,
                received_at_utc TEXT NOT NULL,
                ingested_at_utc TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT '',
                payload_json TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL,
                verify_state TEXT NOT NULL DEFAULT 'PENDING',
                verified_at_utc TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_claim_receipts_scope_bucket
                ON claim_receipts(scope_key, bucket_key);
            CREATE INDEX IF NOT EXISTS idx_claim_receipts_verify
                ON claim_receipts(verify_state, seq_id);
            CREATE INDEX IF NOT EXISTS idx_claim_receipts_verify_ingested
                ON claim_receipts(verify_state, ingested_at_utc);
            CREATE INDEX IF NOT EXISTS idx_claim_receipts_ingested
                ON claim_receipts(ingested_at_utc);

            CREATE TABLE IF NOT EXISTS claim_receipt_chain_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                head_seq INTEGER NOT NULL DEFAULT 0,
                head_hash TEXT NOT NULL DEFAULT '""" + GENESIS_RECEIPT_HASH + """',
                total_count INTEGER NOT NULL DEFAULT 0,
                pending_count INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO claim_receipt_chain_meta (id) VALUES (1);

            CREATE TABLE IF NOT EXISTS claim_receipt_bucket_stats (
                scope_key TEXT NOT NULL,
                bucket_key TEXT NOT NULL,
                receipt_count INTEGER NOT NULL DEFAULT 0,
                claim_count INTEGER NOT NULL DEFAULT 0,
                amount_sum REAL NOT NULL DEFAULT 0.0,
                amount_mean REAL NOT NULL DEFAULT 0.0,
                amount_m2 REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (scope_key, bucket_key)
            );

            CREATE TABLE IF NOT EXISTS claim_receipt_verdicts (
                verdict_id TEXT PRIMARY KEY,
                created_at_utc TEXT NOT NULL,
                scope_key TEXT NOT NULL,
                mode TEXT NOT NULL,
                status TEXT NOT NULL,
                tainted INTEGER NOT NULL DEFAULT 0,
                trip_allowed INTEGER NOT NULL DEFAULT 0,
                verdict_json TEXT NOT NULL
            );
            """
        )
        # Forward migration for databases created before the pending counter existed.
        meta_cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(claim_receipt_chain_meta)").fetchall()
        }
        if "pending_count" not in meta_cols:
            self._conn.execute(
                "ALTER TABLE claim_receipt_chain_meta ADD COLUMN pending_count INTEGER NOT NULL DEFAULT 0"
            )
            self._conn.execute(
                "UPDATE claim_receipt_chain_meta SET pending_count = "
                "(SELECT COUNT(*) FROM claim_receipts WHERE verify_state = ?) WHERE id = 1",
                (VERIFY_PENDING,),
            )

    # ------------------------------------------------------------------ meta / lookup

    def get_meta(self) -> tuple[int, str, int]:
        row = self._conn.execute(
            "SELECT head_seq, head_hash, total_count FROM claim_receipt_chain_meta WHERE id = 1"
        ).fetchone()
        return int(row["head_seq"]), str(row["head_hash"]), int(row["total_count"])

    def pending_count(self) -> int:
        """O(1) maintained pending counter (kept transactionally with row state)."""
        row = self._conn.execute(
            "SELECT pending_count AS c FROM claim_receipt_chain_meta WHERE id = 1"
        ).fetchone()
        return int(row["c"])

    def adjust_pending_count(self, delta: int) -> None:
        self._conn.execute(
            "UPDATE claim_receipt_chain_meta SET pending_count = MAX(0, pending_count + ?) WHERE id = 1",
            (int(delta),),
        )

    def find_claim(self, claim_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM claim_receipts WHERE claim_id = ?", (claim_id,)
        ).fetchone()
        return _row_to_entry(row) if row is not None else None

    def get_entry(self, seq_id: int) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM claim_receipts WHERE seq_id = ?", (int(seq_id),)
        ).fetchone()
        return _row_to_entry(row) if row is not None else None

    def head_entry(self) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM claim_receipts ORDER BY seq_id DESC LIMIT 1"
        ).fetchone()
        return _row_to_entry(row) if row is not None else None

    def total_count(self) -> int:
        return int(self._conn.execute("SELECT COUNT(*) AS c FROM claim_receipts").fetchone()["c"])

    # ------------------------------------------------------------------ ingestion

    def insert_receipt(
        self,
        receipt: ClaimReceipt,
        payload: dict[str, Any],
        prev_hash: str,
        entry_hash: str,
        received_at_utc: str,
        ingested_at_utc: str,
    ) -> dict[str, Any]:
        """Atomically insert the chained receipt, advance head and update bucket aggregates."""
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            meta = conn.execute(
                "SELECT head_seq, total_count FROM claim_receipt_chain_meta WHERE id = 1"
            ).fetchone()
            next_seq = int(meta["head_seq"]) + 1

            payload_json = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
            conn.execute(
                """
                INSERT INTO claim_receipts
                    (seq_id, claim_id, receipt_id, scope_key, bucket_key, experiment_id,
                     layer_id, is_claim, claim_amount, received_at_utc, ingested_at_utc,
                     source, payload_json, prev_hash, entry_hash, verify_state)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    next_seq,
                    receipt.claim_id,
                    receipt.receipt_id,
                    receipt.scope_key,
                    receipt.bucket_key,
                    receipt.experiment_id,
                    receipt.layer_id,
                    1 if receipt.is_claim else 0,
                    float(receipt.claim_amount),
                    received_at_utc,
                    ingested_at_utc,
                    receipt.source,
                    payload_json,
                    prev_hash,
                    entry_hash,
                    VERIFY_PENDING,
                ),
            )

            # Incremental Welford accumulator for claim amounts per (scope, bucket).
            stat = conn.execute(
                """
                SELECT receipt_count, claim_count, amount_sum, amount_mean, amount_m2
                FROM claim_receipt_bucket_stats
                WHERE scope_key = ? AND bucket_key = ?
                """,
                (receipt.scope_key, receipt.bucket_key),
            ).fetchone()
            if stat is None:
                n = 1
                mean = float(receipt.claim_amount)
                m2 = 0.0
                claim_count = 1 if receipt.is_claim else 0
                amount_sum = float(receipt.claim_amount)
            else:
                n = int(stat["receipt_count"]) + 1
                mean = float(stat["amount_mean"])
                m2 = float(stat["amount_m2"])
                delta = float(receipt.claim_amount) - mean
                mean += delta / n
                delta2 = float(receipt.claim_amount) - mean
                m2 = max(0.0, m2 + delta * delta2)
                claim_count = int(stat["claim_count"]) + (1 if receipt.is_claim else 0)
                amount_sum = float(stat["amount_sum"]) + float(receipt.claim_amount)
            conn.execute(
                """
                INSERT INTO claim_receipt_bucket_stats
                    (scope_key, bucket_key, receipt_count, claim_count, amount_sum,
                     amount_mean, amount_m2)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_key, bucket_key) DO UPDATE SET
                    receipt_count = excluded.receipt_count,
                    claim_count = excluded.claim_count,
                    amount_sum = excluded.amount_sum,
                    amount_mean = excluded.amount_mean,
                    amount_m2 = excluded.amount_m2
                """,
                (
                    receipt.scope_key,
                    receipt.bucket_key,
                    n,
                    claim_count,
                    amount_sum,
                    mean,
                    m2,
                ),
            )

            conn.execute(
                "UPDATE claim_receipt_chain_meta SET head_seq = ?, head_hash = ?, "
                "total_count = ?, pending_count = pending_count + 1 WHERE id = 1",
                (next_seq, entry_hash, int(meta["total_count"]) + 1),
            )
            conn.execute("COMMIT")
        except sqlite3.IntegrityError as exc:
            conn.execute("ROLLBACK")
            existing = self.find_claim(receipt.claim_id)
            if existing is not None:
                raise ClaimDuplicateError(existing) from exc
            raise
        except Exception:
            conn.execute("ROLLBACK")
            raise

        row = self.get_entry(next_seq)
        assert row is not None
        return row

    # ------------------------------------------------------------------ verification

    def pending_count(self) -> int:
        return int(
            self._conn.execute(
                "SELECT COUNT(*) AS c FROM claim_receipts WHERE verify_state = ?",
                (VERIFY_PENDING,),
            ).fetchone()["c"]
        )

    def oldest_pending_ingested_at(self) -> str | None:
        row = self._conn.execute(
            "SELECT MIN(ingested_at_utc) AS ts FROM claim_receipts WHERE verify_state = ?",
            (VERIFY_PENDING,),
        ).fetchone()
        return None if row["ts"] is None else str(row["ts"])

    def fetch_pending_batch(self, limit: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM claim_receipts WHERE verify_state = ? ORDER BY seq_id ASC LIMIT ?",
            (VERIFY_PENDING, int(limit)),
        ).fetchall()
        return [_row_to_entry(r) for r in rows]

    def mark_verified(self, seq_ids: list[int], verified_at_utc: str) -> int:
        if not seq_ids:
            return 0
        total = 0
        for start in range(0, len(seq_ids), 500):
            chunk = seq_ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            cur = self._conn.execute(
                f"UPDATE claim_receipts SET verify_state = ?, verified_at_utc = ? "
                f"WHERE seq_id IN ({placeholders}) AND verify_state = ?",
                [VERIFY_VERIFIED, verified_at_utc, *chunk, VERIFY_PENDING],
            )
            total += int(cur.rowcount)
        if total:
            self.adjust_pending_count(-total)
        return total

    def mark_tampered(self, seq_ids: list[int]) -> int:
        if not seq_ids:
            return 0
        total = 0
        pending_demoted = 0
        for start in range(0, len(seq_ids), 500):
            chunk = seq_ids[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            pending_row = self._conn.execute(
                f"SELECT COUNT(*) AS c FROM claim_receipts "
                f"WHERE seq_id IN ({placeholders}) AND verify_state = ?",
                [*chunk, VERIFY_PENDING],
            ).fetchone()
            pending_demoted += int(pending_row["c"])
            cur = self._conn.execute(
                f"UPDATE claim_receipts SET verify_state = ? WHERE seq_id IN ({placeholders})",
                [VERIFY_TAMPERED, *chunk],
            )
            total += int(cur.rowcount)
        if pending_demoted:
            self.adjust_pending_count(-pending_demoted)
        return total

    def verified_watermark(self) -> int:
        """Highest seq such that every seq <= it is verified (contiguous prefix)."""
        row = self._conn.execute(
            """
            SELECT MIN(seq_id) AS first_unverified FROM claim_receipts
            WHERE verify_state IN (?, ?)
            """,
            (VERIFY_PENDING, VERIFY_TAMPERED),
        ).fetchone()
        first_unverified = row["first_unverified"]
        if first_unverified is None:
            head = self.head_entry()
            return int(head["seq_id"]) if head is not None else 0
        return int(first_unverified) - 1

    def iter_entries(self, batch_size: int = 1000) -> Iterator[dict[str, Any]]:
        """Stream all chain rows in bounded batches without materializing the ledger."""
        offset = 0
        while True:
            rows = self._conn.execute(
                "SELECT * FROM claim_receipts ORDER BY seq_id ASC LIMIT ? OFFSET ?",
                (int(batch_size), offset),
            ).fetchall()
            if not rows:
                break
            for row in rows:
                yield _row_to_entry(row)
            if len(rows) < batch_size:
                break
            offset += len(rows)

    # ------------------------------------------------------------------ aggregates

    def bucket_stats_rows(self, scope_key: str | None = None) -> list[dict[str, Any]]:
        if scope_key is None or scope_key == "ALL":
            rows = self._conn.execute(
                """
                SELECT scope_key, bucket_key, receipt_count, claim_count,
                       amount_sum, amount_mean, amount_m2
                FROM claim_receipt_bucket_stats
                ORDER BY scope_key ASC, bucket_key ASC
                """
            ).fetchall()
        else:
            rows = self._conn.execute(
                """
                SELECT scope_key, bucket_key, receipt_count, claim_count,
                       amount_sum, amount_mean, amount_m2
                FROM claim_receipt_bucket_stats
                WHERE scope_key = ?
                ORDER BY bucket_key ASC
                """,
                (scope_key,),
            ).fetchall()
        return [
            {
                "scope_key": str(r["scope_key"]),
                "bucket_key": str(r["bucket_key"]),
                "receipt_count": int(r["receipt_count"]),
                "claim_count": int(r["claim_count"]),
                "amount_sum": float(r["amount_sum"]),
                "amount_mean": float(r["amount_mean"]),
                "amount_m2": float(r["amount_m2"]),
            }
            for r in rows
        ]

    def evidence_seq_ids(self, scope_key: str | None = None) -> list[int]:
        if scope_key is None or scope_key == "ALL":
            rows = self._conn.execute(
                "SELECT seq_id FROM claim_receipts ORDER BY seq_id ASC"
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT seq_id FROM claim_receipts WHERE scope_key = ? ORDER BY seq_id ASC",
                (scope_key,),
            ).fetchall()
        return [int(r["seq_id"]) for r in rows]

    def distinct_claim_ids(self, scope_key: str | None = None) -> int:
        if scope_key is None or scope_key == "ALL":
            row = self._conn.execute(
                "SELECT COUNT(DISTINCT claim_id) AS c FROM claim_receipts"
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT COUNT(DISTINCT claim_id) AS c FROM claim_receipts WHERE scope_key = ?",
                (scope_key,),
            ).fetchone()
        return int(row["c"])

    # ------------------------------------------------------------------ verdicts

    def save_verdict(self, verdict_doc: dict[str, Any]) -> None:
        self._conn.execute(
            """
            INSERT INTO claim_receipt_verdicts
                (verdict_id, created_at_utc, scope_key, mode, status, tainted,
                 trip_allowed, verdict_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(verdict_id) DO UPDATE SET
                created_at_utc = excluded.created_at_utc,
                scope_key = excluded.scope_key,
                mode = excluded.mode,
                status = excluded.status,
                tainted = excluded.tainted,
                trip_allowed = excluded.trip_allowed,
                verdict_json = excluded.verdict_json
            """,
            (
                verdict_doc["verdict_id"],
                verdict_doc.get("created_at_utc", ""),
                verdict_doc.get("scope_key", "ALL"),
                verdict_doc.get("mode", "CONFIRMED"),
                verdict_doc.get("status", ""),
                1 if verdict_doc.get("tainted") else 0,
                1 if verdict_doc.get("trip_allowed") else 0,
                json.dumps(verdict_doc, sort_keys=True, ensure_ascii=False),
            ),
        )

    def list_verdicts(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT verdict_id, verdict_json FROM claim_receipt_verdicts ORDER BY rowid ASC"
        ).fetchall()
        return [
            {"verdict_id": str(r["verdict_id"]), "verdict": json.loads(str(r["verdict_json"]))}
            for r in rows
        ]

    def get_verdict_doc(self, verdict_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT verdict_json FROM claim_receipt_verdicts WHERE verdict_id = ?",
            (verdict_id,),
        ).fetchone()
        return json.loads(str(row["verdict_json"])) if row is not None else None
