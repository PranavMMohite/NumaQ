"""ACID double-entry ledger storage.

Primary adapter: PostgreSQL (psycopg2).  Automatic fallback: SQLite in
``data/numaq.db``. Both adapters expose the same methods and enforce the
same invariants:

* one ``DEBIT`` (sender) and one ``CREDIT`` (receiver) per SETTLED transaction;
* transaction row, account balance updates and ledger rows commit atomically;
* HELD/BLOCKED decisions are recorded without moving customer funds;
* ``idempotency_key`` is UNIQUE at the database level as a second line of
  defence behind the Redis idempotency claim.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

logger = logging.getLogger("numaq.storage")

SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    account_id  TEXT PRIMARY KEY,
    vpa         TEXT NOT NULL UNIQUE,
    balance_inr REAL NOT NULL DEFAULT 100000.00,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transactions (
    tx_id             TEXT PRIMARY KEY,
    idempotency_key   TEXT NOT NULL UNIQUE,
    sender_vpa        TEXT NOT NULL,
    receiver_vpa      TEXT NOT NULL,
    amount_inr        REAL NOT NULL,
    city_code         TEXT NOT NULL,
    is_new_device     INTEGER NOT NULL DEFAULT 0,
    status            TEXT NOT NULL CHECK (status IN ('SETTLED', 'HELD', 'BLOCKED', 'DLQ')),
    fraud_prob        REAL,
    expected_loss_inr REAL,
    inference_ms      REAL,
    zscore            REAL,
    top_reasons       TEXT NOT NULL DEFAULT '[]',
    created_at        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS ledger_entries (
    entry_id    TEXT PRIMARY KEY,
    tx_id       TEXT NOT NULL REFERENCES transactions(tx_id) ON DELETE RESTRICT,
    account_vpa TEXT NOT NULL,
    entry_type  TEXT NOT NULL CHECK (entry_type IN ('DEBIT', 'CREDIT')),
    amount_inr  REAL NOT NULL CHECK (amount_inr > 0),
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transactions_created_at ON transactions (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_transactions_status ON transactions (status);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ledger_tx_entry ON ledger_entries (tx_id, entry_type);
CREATE INDEX IF NOT EXISTS idx_ledger_tx_id ON ledger_entries (tx_id);
CREATE INDEX IF NOT EXISTS idx_ledger_created_at ON ledger_entries (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_ledger_account_vpa ON ledger_entries (account_vpa);
"""


class LedgerError(RuntimeError):
    """Base storage exception."""


class DuplicateTransactionError(LedgerError):
    """Raised when an idempotency key has already been committed."""


class InsufficientFundsError(LedgerError):
    """Raised when a SETTLED instruction would overdraw the sender wallet."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    raise TypeError(f"Unsupported timestamp value: {value!r}")


def _iso(value: Any) -> str:
    return _as_datetime(value).astimezone(timezone.utc).isoformat()


def _account_id(vpa: str) -> str:
    return "acct_" + hashlib.sha256(vpa.encode("utf-8")).hexdigest()[:24]


def _normalize_tx(tx: dict[str, Any]) -> dict[str, Any]:
    reasons = tx.get("top_reasons") or []
    if isinstance(reasons, str):
        try:
            reasons = json.loads(reasons)
        except json.JSONDecodeError:
            reasons = []
    return {
        "tx_id": str(tx["tx_id"]),
        "idempotency_key": str(tx["idempotency_key"]),
        "sender_vpa": str(tx["sender_vpa"]),
        "receiver_vpa": str(tx["receiver_vpa"]),
        "amount_inr": round(float(tx["amount_inr"]), 2),
        "city_code": str(tx["city_code"]),
        "is_new_device": bool(tx.get("is_new_device", False)),
        "status": str(tx["status"]),
        "fraud_prob": float(tx["fraud_prob"]) if tx.get("fraud_prob") is not None else 0.0,
        "expected_loss_inr": round(float(tx.get("expected_loss_inr") or 0.0), 2),
        "inference_ms": float(tx["inference_ms"]) if tx.get("inference_ms") is not None else 0.0,
        "zscore": float(tx["zscore"]) if tx.get("zscore") is not None else 0.0,
        "top_reasons": list(reasons),
        "created_at": _as_datetime(tx.get("created_at") or _now()),
    }


def _ledger_entry_from_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    return {
        "entry_id": data["entry_id"],
        "tx_id": data["tx_id"],
        "account_vpa": data["account_vpa"],
        "entry_type": data["entry_type"],
        "amount_inr": round(float(data["amount_inr"]), 2),
        "created_at": _iso(data["created_at"]),
    }


def _tx_from_row(row: Any, ledger_entries: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    data = dict(row)
    reasons = data.get("top_reasons") or []
    if isinstance(reasons, str):
        try:
            reasons = json.loads(reasons)
        except json.JSONDecodeError:
            reasons = []
    return {
        "tx_id": data["tx_id"],
        "idempotency_key": data["idempotency_key"],
        "sender_vpa": data["sender_vpa"],
        "receiver_vpa": data["receiver_vpa"],
        "amount_inr": round(float(data["amount_inr"]), 2),
        "city_code": data["city_code"],
        "is_new_device": bool(data["is_new_device"]),
        "status": data["status"],
        "fraud_prob": float(data["fraud_prob"] or 0.0),
        "expected_loss_inr": round(float(data["expected_loss_inr"] or 0.0), 2),
        "inference_ms": float(data["inference_ms"] or 0.0),
        "zscore": round(float(data["zscore"] or 0.0), 6),
        "top_reasons": reasons if isinstance(reasons, list) else [],
        "created_at": _iso(data["created_at"]),
        "ledger_entries": ledger_entries or [],
    }


class LedgerStore:
    """Unified storage facade for PostgreSQL and SQLite."""

    def __init__(self, database_url: str, sqlite_path: str | Path):
        self.database_url = (database_url or "").strip()
        self.sqlite_path = Path(sqlite_path)
        self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        self.mode = "local-fallback"
        self.backend = "sqlite"
        self._write_lock = threading.RLock()
        self._pg_pool = None
        self._closed = False

        if self.database_url:
            try:
                self._init_postgres()
            except Exception as exc:  # noqa: BLE001 - intentional graceful degradation
                logger.warning(
                    "PostgreSQL unavailable (%s); using SQLite fallback at %s",
                    exc,
                    self.sqlite_path,
                )
                self._pg_pool = None
                self.mode = "local-fallback"
                self.backend = "sqlite"

        if self._pg_pool is None:
            self._init_sqlite()

    # ------------------------------------------------------------------ setup
    def _init_postgres(self) -> None:
        import psycopg2  # noqa: F401
        from psycopg2.pool import ThreadedConnectionPool

        dsn = self.database_url
        if dsn.startswith("postgres://"):
            dsn = "postgresql://" + dsn[len("postgres://") :]
        pool = ThreadedConnectionPool(1, 12, dsn=dsn, connect_timeout=5)
        init_sql_path = Path(__file__).resolve().parents[1] / "sql" / "init.sql"
        init_sql = init_sql_path.read_text(encoding="utf-8")
        conn = pool.getconn()
        try:
            conn.autocommit = True
            with conn.cursor() as cur:
                cur.execute(init_sql)
                cur.execute("SELECT 1")
        finally:
            pool.putconn(conn)
        self._pg_pool = pool
        self.mode = "cloud"
        self.backend = "postgres"
        logger.info("LedgerStore connected to PostgreSQL")

    def _init_sqlite(self) -> None:
        self.mode = "local-fallback"
        self.backend = "sqlite"
        conn = sqlite3.connect(str(self.sqlite_path), timeout=30, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(SQLITE_SCHEMA)
        finally:
            conn.close()
        logger.info("LedgerStore using SQLite fallback at %s", self.sqlite_path)

    def _sqlite_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.sqlite_path), timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @contextmanager
    def _pg_connection(self) -> Iterator[Any]:
        if self._pg_pool is None:
            raise LedgerError("PostgreSQL pool is not initialized")
        conn = self._pg_pool.getconn()
        try:
            yield conn
        finally:
            self._pg_pool.putconn(conn)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._pg_pool is not None:
            self._pg_pool.closeall()

    # ------------------------------------------------------------- mutations
    def settle_transaction(self, tx: dict[str, Any]) -> dict[str, Any]:
        """Atomically post a SETTLED transaction and its double-entry ledger."""
        if self.backend == "postgres":
            return self._settle_postgres(tx)
        return self._settle_sqlite(tx)

    def record_transaction(self, tx: dict[str, Any]) -> dict[str, Any]:
        """Persist a HELD/BLOCKED/DLQ decision without touching funds."""
        normalized = _normalize_tx(tx)
        if normalized["status"] == "SETTLED":
            raise ValueError("Use settle_transaction() for SETTLED transactions")
        if normalized["status"] not in {"HELD", "BLOCKED", "DLQ"}:
            raise ValueError(f"Unsupported status: {normalized['status']}")

        if self.backend == "postgres":
            return self._record_postgres(normalized)
        return self._record_sqlite(normalized)

    def _settle_sqlite(self, tx: dict[str, Any]) -> dict[str, Any]:
        t = _normalize_tx(tx)
        t["status"] = "SETTLED"
        created_at = t["created_at"].isoformat()
        debit_id = f"led_{uuid.uuid4().hex}"
        credit_id = f"led_{uuid.uuid4().hex}"
        conn = self._sqlite_conn()
        try:
            with self._write_lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    now = _now().isoformat()
                    for vpa in (t["sender_vpa"], t["receiver_vpa"]):
                        conn.execute(
                            "INSERT INTO accounts (account_id, vpa, balance_inr, updated_at) "
                            "VALUES (?, ?, 100000.00, ?) ON CONFLICT(vpa) DO NOTHING",
                            (_account_id(vpa), vpa, now),
                        )
                    sender = conn.execute(
                        "SELECT balance_inr FROM accounts WHERE vpa = ?",
                        (t["sender_vpa"],),
                    ).fetchone()
                    receiver = conn.execute(
                        "SELECT balance_inr FROM accounts WHERE vpa = ?",
                        (t["receiver_vpa"],),
                    ).fetchone()
                    if sender is None or receiver is None:
                        raise LedgerError("Account provisioning failed")
                    balance = round(float(sender["balance_inr"]), 2)
                    if balance + 1e-9 < t["amount_inr"]:
                        raise InsufficientFundsError(
                            f"Sender {t['sender_vpa']} has ₹{balance:.2f}, needs ₹{t['amount_inr']:.2f}"
                        )
                    try:
                        conn.execute(
                            "INSERT INTO transactions (tx_id, idempotency_key, sender_vpa, "
                            "receiver_vpa, amount_inr, city_code, is_new_device, status, "
                            "fraud_prob, expected_loss_inr, inference_ms, zscore, top_reasons, "
                            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                t["tx_id"],
                                t["idempotency_key"],
                                t["sender_vpa"],
                                t["receiver_vpa"],
                                t["amount_inr"],
                                t["city_code"],
                                int(t["is_new_device"]),
                                "SETTLED",
                                t["fraud_prob"],
                                t["expected_loss_inr"],
                                t["inference_ms"],
                                t["zscore"],
                                json.dumps(t["top_reasons"], ensure_ascii=False),
                                created_at,
                            ),
                        )
                    except sqlite3.IntegrityError as exc:
                        if "idempotency_key" in str(exc) or "UNIQUE" in str(exc).upper():
                            raise DuplicateTransactionError(
                                f"Idempotency key already committed: {t['idempotency_key']}"
                            ) from exc
                        raise
                    receiver_balance = round(float(receiver["balance_inr"]), 2)
                    conn.execute(
                        "UPDATE accounts SET balance_inr = ?, updated_at = ? WHERE vpa = ?",
                        (round(balance - t["amount_inr"], 2), now, t["sender_vpa"]),
                    )
                    conn.execute(
                        "UPDATE accounts SET balance_inr = ?, updated_at = ? WHERE vpa = ?",
                        (round(receiver_balance + t["amount_inr"], 2), now, t["receiver_vpa"]),
                    )
                    conn.execute(
                        "INSERT INTO ledger_entries (entry_id, tx_id, account_vpa, entry_type, "
                        "amount_inr, created_at) VALUES (?, ?, ?, 'DEBIT', ?, ?)",
                        (debit_id, t["tx_id"], t["sender_vpa"], t["amount_inr"], created_at),
                    )
                    conn.execute(
                        "INSERT INTO ledger_entries (entry_id, tx_id, account_vpa, entry_type, "
                        "amount_inr, created_at) VALUES (?, ?, ?, 'CREDIT', ?, ?)",
                        (credit_id, t["tx_id"], t["receiver_vpa"], t["amount_inr"], created_at),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
        finally:
            conn.close()

        ledger = [
            {
                "entry_id": debit_id,
                "tx_id": t["tx_id"],
                "account_vpa": t["sender_vpa"],
                "entry_type": "DEBIT",
                "amount_inr": t["amount_inr"],
                "created_at": created_at,
            },
            {
                "entry_id": credit_id,
                "tx_id": t["tx_id"],
                "account_vpa": t["receiver_vpa"],
                "entry_type": "CREDIT",
                "amount_inr": t["amount_inr"],
                "created_at": created_at,
            },
        ]
        return {
            **t,
            "status": "SETTLED",
            "is_new_device": bool(t["is_new_device"]),
            "created_at": _iso(created_at),
            "ledger_entries": ledger,
        }

    def _settle_postgres(self, tx: dict[str, Any]) -> dict[str, Any]:
        import psycopg2
        from psycopg2.extras import Json

        t = _normalize_tx(tx)
        t["status"] = "SETTLED"
        debit_id = f"led_{uuid.uuid4().hex}"
        credit_id = f"led_{uuid.uuid4().hex}"
        now = _now()
        with self._pg_connection() as conn:
            try:
                conn.autocommit = False
                with conn.cursor() as cur:
                    for vpa in (t["sender_vpa"], t["receiver_vpa"]):
                        cur.execute(
                            "INSERT INTO accounts (account_id, vpa, balance_inr, updated_at) "
                            "VALUES (%s, %s, 100000.00, %s) ON CONFLICT (vpa) DO NOTHING",
                            (_account_id(vpa), vpa, now),
                        )
                    cur.execute(
                        "SELECT balance_inr FROM accounts WHERE vpa = %s FOR UPDATE",
                        (t["sender_vpa"],),
                    )
                    sender = cur.fetchone()
                    cur.execute(
                        "SELECT balance_inr FROM accounts WHERE vpa = %s FOR UPDATE",
                        (t["receiver_vpa"],),
                    )
                    receiver = cur.fetchone()
                    if sender is None or receiver is None:
                        raise LedgerError("Account provisioning failed")
                    balance = round(float(sender[0]), 2)
                    if balance + 1e-9 < t["amount_inr"]:
                        raise InsufficientFundsError(
                            f"Sender {t['sender_vpa']} has ₹{balance:.2f}, needs ₹{t['amount_inr']:.2f}"
                        )
                    try:
                        cur.execute(
                            "INSERT INTO transactions (tx_id, idempotency_key, sender_vpa, "
                            "receiver_vpa, amount_inr, city_code, is_new_device, status, "
                            "fraud_prob, expected_loss_inr, inference_ms, zscore, top_reasons, "
                            "created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
                            "%s, %s, %s)",
                            (
                                t["tx_id"],
                                t["idempotency_key"],
                                t["sender_vpa"],
                                t["receiver_vpa"],
                                t["amount_inr"],
                                t["city_code"],
                                t["is_new_device"],
                                "SETTLED",
                                t["fraud_prob"],
                                t["expected_loss_inr"],
                                t["inference_ms"],
                                t["zscore"],
                                Json(t["top_reasons"]),
                                now,
                            ),
                        )
                    except psycopg2.errors.UniqueViolation as exc:
                        raise DuplicateTransactionError(
                            f"Idempotency key already committed: {t['idempotency_key']}"
                        ) from exc
                    receiver_balance = round(float(receiver[0]), 2)
                    cur.execute(
                        "UPDATE accounts SET balance_inr = balance_inr - %s, updated_at = %s "
                        "WHERE vpa = %s",
                        (t["amount_inr"], now, t["sender_vpa"]),
                    )
                    cur.execute(
                        "UPDATE accounts SET balance_inr = balance_inr + %s, updated_at = %s "
                        "WHERE vpa = %s",
                        (t["amount_inr"], now, t["receiver_vpa"]),
                    )
                    cur.execute(
                        "INSERT INTO ledger_entries (entry_id, tx_id, account_vpa, entry_type, "
                        "amount_inr, created_at) VALUES (%s, %s, %s, 'DEBIT', %s, %s)",
                        (debit_id, t["tx_id"], t["sender_vpa"], t["amount_inr"], now),
                    )
                    cur.execute(
                        "INSERT INTO ledger_entries (entry_id, tx_id, account_vpa, entry_type, "
                        "amount_inr, created_at) VALUES (%s, %s, %s, 'CREDIT', %s, %s)",
                        (credit_id, t["tx_id"], t["receiver_vpa"], t["amount_inr"], now),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.autocommit = True
        created = now.isoformat()
        ledger = [
            {
                "entry_id": debit_id,
                "tx_id": t["tx_id"],
                "account_vpa": t["sender_vpa"],
                "entry_type": "DEBIT",
                "amount_inr": t["amount_inr"],
                "created_at": created,
            },
            {
                "entry_id": credit_id,
                "tx_id": t["tx_id"],
                "account_vpa": t["receiver_vpa"],
                "entry_type": "CREDIT",
                "amount_inr": t["amount_inr"],
                "created_at": created,
            },
        ]
        return {
            **t,
            "status": "SETTLED",
            "is_new_device": bool(t["is_new_device"]),
            "created_at": created,
            "ledger_entries": ledger,
        }

    def _record_sqlite(self, t: dict[str, Any]) -> dict[str, Any]:
        conn = self._sqlite_conn()
        try:
            with self._write_lock:
                try:
                    conn.execute(
                        "INSERT INTO transactions (tx_id, idempotency_key, sender_vpa, "
                        "receiver_vpa, amount_inr, city_code, is_new_device, status, fraud_prob, "
                        "expected_loss_inr, inference_ms, zscore, top_reasons, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            t["tx_id"],
                            t["idempotency_key"],
                            t["sender_vpa"],
                            t["receiver_vpa"],
                            t["amount_inr"],
                            t["city_code"],
                            int(t["is_new_device"]),
                            t["status"],
                            t["fraud_prob"],
                            t["expected_loss_inr"],
                            t["inference_ms"],
                            t["zscore"],
                            json.dumps(t["top_reasons"], ensure_ascii=False),
                            t["created_at"].isoformat(),
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    if "idempotency_key" in str(exc) or "UNIQUE" in str(exc).upper():
                        raise DuplicateTransactionError(
                            f"Idempotency key already committed: {t['idempotency_key']}"
                        ) from exc
                    raise
        finally:
            conn.close()
        return {
            **t,
            "is_new_device": bool(t["is_new_device"]),
            "created_at": _iso(t["created_at"]),
            "ledger_entries": [],
        }

    def _record_postgres(self, t: dict[str, Any]) -> dict[str, Any]:
        import psycopg2
        from psycopg2.extras import Json

        with self._pg_connection() as conn:
            try:
                conn.autocommit = False
                with conn.cursor() as cur:
                    cur.execute(
                        "INSERT INTO transactions (tx_id, idempotency_key, sender_vpa, "
                        "receiver_vpa, amount_inr, city_code, is_new_device, status, fraud_prob, "
                        "expected_loss_inr, inference_ms, zscore, top_reasons, created_at) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                        (
                            t["tx_id"],
                            t["idempotency_key"],
                            t["sender_vpa"],
                            t["receiver_vpa"],
                            t["amount_inr"],
                            t["city_code"],
                            t["is_new_device"],
                            t["status"],
                            t["fraud_prob"],
                            t["expected_loss_inr"],
                            t["inference_ms"],
                            t["zscore"],
                            Json(t["top_reasons"]),
                            t["created_at"],
                        ),
                    )
                conn.commit()
            except psycopg2.errors.UniqueViolation as exc:
                conn.rollback()
                raise DuplicateTransactionError(
                    f"Idempotency key already committed: {t['idempotency_key']}"
                ) from exc
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.autocommit = True
        return {
            **t,
            "is_new_device": bool(t["is_new_device"]),
            "created_at": _iso(t["created_at"]),
            "ledger_entries": [],
        }

    # ----------------------------------------------------------------- reads
    def list_transactions(self, limit: int = 50, status: str | None = None) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        if self.backend == "postgres":
            rows: list[Any]
            with self._pg_connection() as conn:
                with conn.cursor() as cur:
                    if status:
                        cur.execute(
                            "SELECT * FROM transactions WHERE status = %s "
                            "ORDER BY created_at DESC, tx_id DESC LIMIT %s",
                            (status, limit),
                        )
                    else:
                        cur.execute(
                            "SELECT * FROM transactions ORDER BY created_at DESC, tx_id DESC LIMIT %s",
                            (limit,),
                        )
                    rows = cur.fetchall()
            return self._attach_ledger_postgres([_tx_from_row(r) for r in rows], limit)

        conn = self._sqlite_conn()
        try:
            if status:
                rows = conn.execute(
                    "SELECT * FROM transactions WHERE status = ? "
                    "ORDER BY created_at DESC, tx_id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM transactions ORDER BY created_at DESC, tx_id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        finally:
            conn.close()
        transactions = [_tx_from_row(r) for r in rows]
        return self._attach_ledger_sqlite(transactions)

    def _attach_ledger_sqlite(self, transactions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not transactions:
            return transactions
        ids = [t["tx_id"] for t in transactions]
        conn = self._sqlite_conn()
        try:
            placeholders = ",".join("?" for _ in ids)
            rows = conn.execute(
                f"SELECT * FROM ledger_entries WHERE tx_id IN ({placeholders}) "
                "ORDER BY created_at ASC, entry_type DESC",
                ids,
            ).fetchall()
        finally:
            conn.close()
        by_tx: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            entry = _ledger_entry_from_row(row)
            by_tx.setdefault(entry["tx_id"], []).append(entry)
        for tx in transactions:
            tx["ledger_entries"] = by_tx.get(tx["tx_id"], [])
        return transactions

    def _attach_ledger_postgres(
        self, transactions: list[dict[str, Any]], limit: int
    ) -> list[dict[str, Any]]:
        if not transactions:
            return transactions
        ids = [t["tx_id"] for t in transactions]
        with self._pg_connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM ledger_entries WHERE tx_id = ANY(%s) "
                    "ORDER BY created_at ASC, entry_type DESC",
                    (ids,),
                )
                rows = cur.fetchall()
        by_tx: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            entry = _ledger_entry_from_row(row)
            by_tx.setdefault(entry["tx_id"], []).append(entry)
        for tx in transactions:
            tx["ledger_entries"] = by_tx.get(tx["tx_id"], [])
        return transactions

    def list_ledger(self, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        if self.backend == "postgres":
            with self._pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT le.entry_id, le.tx_id, le.account_vpa, le.entry_type, "
                        "le.amount_inr, le.created_at, t.sender_vpa, t.receiver_vpa, t.status "
                        "FROM ledger_entries le JOIN transactions t ON t.tx_id = le.tx_id "
                        "ORDER BY le.created_at DESC, le.entry_id DESC LIMIT %s",
                        (limit,),
                    )
                    rows = cur.fetchall()
        else:
            conn = self._sqlite_conn()
            try:
                rows = conn.execute(
                    "SELECT le.entry_id, le.tx_id, le.account_vpa, le.entry_type, "
                    "le.amount_inr, le.created_at, t.sender_vpa, t.receiver_vpa, t.status "
                    "FROM ledger_entries le JOIN transactions t ON t.tx_id = le.tx_id "
                    "ORDER BY le.created_at DESC, le.entry_id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            finally:
                conn.close()
        result: list[dict[str, Any]] = []
        for row in rows:
            d = dict(row)
            result.append(
                {
                    "entry_id": d["entry_id"],
                    "tx_id": d["tx_id"],
                    "account_vpa": d["account_vpa"],
                    "entry_type": d["entry_type"],
                    "amount_inr": round(float(d["amount_inr"]), 2),
                    "created_at": _iso(d["created_at"]),
                    "sender_vpa": d["sender_vpa"],
                    "receiver_vpa": d["receiver_vpa"],
                    "status": d["status"],
                }
            )
        return result

    def ledger_invariant(self) -> dict[str, Any]:
        query = (
            "SELECT "
            "COALESCE(SUM(CASE WHEN entry_type = 'DEBIT' THEN amount_inr ELSE 0 END), 0) AS debit_total, "
            "COALESCE(SUM(CASE WHEN entry_type = 'CREDIT' THEN amount_inr ELSE 0 END), 0) AS credit_total, "
            "COUNT(*) AS entry_count "
            "FROM ledger_entries"
        )
        if self.backend == "postgres":
            with self._pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(query)
                    row = cur.fetchone()
        else:
            conn = self._sqlite_conn()
            try:
                row = conn.execute(query).fetchone()
            finally:
                conn.close()
        debit = round(float(row[0]), 2)
        credit = round(float(row[1]), 2)
        difference = round(debit - credit, 2)
        return {
            "debit_total": debit,
            "credit_total": credit,
            "difference": difference,
            "balanced": abs(difference) < 0.005,
            "entry_count": int(row[2]),
        }

    def summary(self) -> dict[str, Any]:
        if self.backend == "postgres":
            with self._pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT status, COUNT(*), COALESCE(SUM(amount_inr), 0) FROM transactions GROUP BY status")
                    rows = cur.fetchall()
                    cur.execute("SELECT COUNT(*) FROM transactions")
                    total = int(cur.fetchone()[0])
                    cur.execute("SELECT COALESCE(SUM(amount_inr), 0) FROM transactions WHERE status = 'SETTLED'")
                    settled_volume = float(cur.fetchone()[0])
                    cur.execute(
                        "SELECT COALESCE(SUM(amount_inr), 0), COALESCE(SUM(expected_loss_inr), 0) "
                        "FROM transactions WHERE status IN ('HELD', 'BLOCKED')"
                    )
                    flagged = cur.fetchone()
        else:
            conn = self._sqlite_conn()
            try:
                rows = conn.execute(
                    "SELECT status, COUNT(*), COALESCE(SUM(amount_inr), 0) "
                    "FROM transactions GROUP BY status"
                ).fetchall()
                total = int(conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0])
                settled_volume = float(
                    conn.execute(
                        "SELECT COALESCE(SUM(amount_inr), 0) FROM transactions WHERE status = 'SETTLED'"
                    ).fetchone()[0]
                )
                flagged = conn.execute(
                    "SELECT COALESCE(SUM(amount_inr), 0), COALESCE(SUM(expected_loss_inr), 0) "
                    "FROM transactions WHERE status IN ('HELD', 'BLOCKED')"
                ).fetchone()
            finally:
                conn.close()
        counts = {"SETTLED": 0, "HELD": 0, "BLOCKED": 0, "DLQ": 0}
        volume_by_status: dict[str, float] = {}
        for status, count, amount in rows:
            counts[str(status)] = int(count)
            volume_by_status[str(status)] = round(float(amount), 2)
        return {
            "total_transactions": total,
            "status_counts": counts,
            "volume_by_status_inr": volume_by_status,
            "settled_volume_inr": round(float(settled_volume), 2),
            "fraud_prevented_inr": round(float(flagged[0]), 2),
            "expected_loss_prevented_inr": round(float(flagged[1]), 2),
            "flagged_count": counts["HELD"] + counts["BLOCKED"],
        }

    def recent_amounts(self, limit: int = 300) -> list[float]:
        limit = max(1, min(int(limit), 2000))
        if self.backend == "postgres":
            with self._pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT amount_inr FROM transactions ORDER BY created_at DESC, tx_id DESC LIMIT %s",
                        (limit,),
                    )
                    rows = cur.fetchall()
        else:
            conn = self._sqlite_conn()
            try:
                rows = conn.execute(
                    "SELECT amount_inr FROM transactions ORDER BY created_at DESC, tx_id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            finally:
                conn.close()
        values = [float(r[0]) for r in rows]
        values.reverse()
        return values

    def recent_inference_ms(self, limit: int = 300) -> list[float]:
        limit = max(1, min(int(limit), 2000))
        if self.backend == "postgres":
            with self._pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT inference_ms FROM transactions WHERE inference_ms IS NOT NULL "
                        "ORDER BY created_at DESC, tx_id DESC LIMIT %s",
                        (limit,),
                    )
                    rows = cur.fetchall()
        else:
            conn = self._sqlite_conn()
            try:
                rows = conn.execute(
                    "SELECT inference_ms FROM transactions WHERE inference_ms IS NOT NULL "
                    "ORDER BY created_at DESC, tx_id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            finally:
                conn.close()
        return [float(r[0]) for r in rows if r[0] is not None]

    def recent_risk_rows(self, limit: int = 500) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 2000))
        query = (
            "SELECT tx_id, status, amount_inr, fraud_prob, expected_loss_inr "
            "FROM transactions WHERE fraud_prob IS NOT NULL "
            "ORDER BY created_at DESC, tx_id DESC LIMIT "
        )
        if self.backend == "postgres":
            with self._pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(query + "%s", (limit,))
                    rows = cur.fetchall()
        else:
            conn = self._sqlite_conn()
            try:
                rows = conn.execute(query + "?", (limit,)).fetchall()
            finally:
                conn.close()
        return [
            {
                "tx_id": r[0],
                "status": r[1],
                "amount_inr": float(r[2]),
                "fraud_prob": float(r[3]),
                "expected_loss_inr": float(r[4] or 0.0),
            }
            for r in rows
        ]

    def get_transaction(self, tx_id: str) -> dict[str, Any] | None:
        if self.backend == "postgres":
            with self._pg_connection() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT * FROM transactions WHERE tx_id = %s", (tx_id,))
                    row = cur.fetchone()
                    if row is None:
                        return None
                    cur.execute(
                        "SELECT * FROM ledger_entries WHERE tx_id = %s ORDER BY created_at ASC, entry_type DESC",
                        (tx_id,),
                    )
                    ledger_rows = cur.fetchall()
            tx = _tx_from_row(row, [_ledger_entry_from_row(r) for r in ledger_rows])
            return tx
        conn = self._sqlite_conn()
        try:
            row = conn.execute("SELECT * FROM transactions WHERE tx_id = ?", (tx_id,)).fetchone()
            if row is None:
                return None
            ledger_rows = conn.execute(
                "SELECT * FROM ledger_entries WHERE tx_id = ? ORDER BY created_at ASC, entry_type DESC",
                (tx_id,),
            ).fetchall()
        finally:
            conn.close()
        return _tx_from_row(row, [_ledger_entry_from_row(r) for r in ledger_rows])
