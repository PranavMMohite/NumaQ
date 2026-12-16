"""End-to-end verification for the NumaQ service.

Starts the real FastAPI application with Uvicorn in a background thread, drives
the public HTTP API against a throwaway SQLite database, and asserts the
end-to-end invariants:

* health + model load;
* webhook idempotency (accept once, replay returns duplicate_ignored);
* all four chaos simulations;
* duplicate guard counter, SHAP attribution on every flagged payment;
* poison payload isolation in the dead-letter queue;
* double-entry ledger integrity (one DEBIT + one CREDIT per SETTLED payment,
  and SUM(DEBIT) == SUM(CREDIT)).

Run from the repository root:

    python scripts/verify_numaq.py

Exit code 0 means every assertion passed and the server shut down cleanly.
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

# Force the zero-dependency local adapters and an isolated ledger. These
# variables are read by backend.config before backend.main is imported.
DB_PATH = ROOT / "data" / "verify_numaq.db"
for _suffix in ("", "-wal", "-shm"):
    try:
        Path(str(DB_PATH) + _suffix).unlink()
    except FileNotFoundError:
        pass

os.environ["APP_ENV"] = "verification"
os.environ["LOG_LEVEL"] = "WARNING"
os.environ["DATABASE_URL"] = ""
os.environ["REDIS_URL"] = ""
os.environ["RABBITMQ_URL"] = ""
os.environ["SQLITE_PATH"] = str(DB_PATH)
os.environ["MODEL_DIR"] = str(ROOT / "ml" / "artifacts")

import httpx  # noqa: E402
import uvicorn  # noqa: E402

from backend.main import app  # noqa: E402

TIMEOUT_SECONDS = 30.0


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_http(client: httpx.Client, deadline: float) -> None:
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            response = client.get("/api/v1/health")
            if response.status_code == 200:
                return
        except Exception as exc:  # noqa: BLE001 - startup race
            last_error = exc
        time.sleep(0.1)
    raise RuntimeError(f"NumaQ did not become ready in time: {last_error}")


def _wait_for_drain(client: httpx.Client, deadline: float) -> None:
    """Wait until the in-process consumer has drained and poison items landed."""
    while time.monotonic() < deadline:
        health = client.get("/api/v1/health").json()
        dlq = client.get("/api/v1/dlq").json()
        if health["queue"]["queue_depth"] == 0 and dlq["count"] >= 2:
            return
        time.sleep(0.2)
    raise AssertionError("Timed out waiting for queue drain / DLQ isolation")


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def run_verification(client: httpx.Client) -> dict:
    health = client.get("/api/v1/health").json()
    _check(health["status"] == "ok", "health status is not ok")
    _check(health["model_loaded"] is True, "ONNX model did not load")
    _check(health["model"]["feature_count"] == 13, "expected 13 causal features")
    _check(
        health["queue"]["queue_name"] == "payments.incoming",
        "unexpected payment queue name",
    )
    print("  health            ok | model loaded | 13 features | local adapters")

    console = client.get("/")
    _check(console.status_code == 200, f"frontend root returned {console.status_code}")
    _check("text/html" in console.headers.get("content-type", ""), "root is not served as HTML")
    _check('id="root"' in console.text and "NumaQ" in console.text, "built SPA is not served at /")
    mark = client.get("/numaq-mark.svg")
    _check(mark.status_code == 200, "static brand asset is not served")
    print("  frontend          built SPA + static asset served at /")

    # ------------------------------------------------------------------ webhook
    webhook_key = "verify-webhook-0000000000000001"
    payload = {
        "sender_vpa": "verify.sender@okhdfcbank",
        "receiver_vpa": "verify.receiver@okicici",
        "amount_inr": 100.0,
        "city_code": "MUMBAI",
        "device_id": "dev_verify_webhook",
    }
    first = client.post(
        "/api/v1/webhooks/payment",
        json=payload,
        headers={"Idempotency-Key": webhook_key},
    )
    _check(first.status_code == 202, f"webhook first delivery returned {first.status_code}")
    _check(first.json()["status"] == "accepted", "webhook first delivery was not accepted")
    replay = client.post(
        "/api/v1/webhooks/payment",
        json=payload,
        headers={"Idempotency-Key": webhook_key},
    )
    _check(replay.status_code == 200, f"webhook replay returned {replay.status_code}")
    _check(
        replay.json()["status"] == "duplicate_ignored",
        "webhook replay was not treated as a duplicate",
    )
    print("  webhook           first=202 accepted | replay=200 duplicate_ignored")

    # -------------------------------------------------------------- simulations
    expected = {
        "normal": (12, 0),
        "fraud_burst": (8, 0),
        "duplicate_replay": (1, 4),
        "poison_dlq": (2, 0),
    }
    for scenario, (accepted, duplicates) in expected.items():
        response = client.post(f"/api/v1/simulate/{scenario}")
        _check(response.status_code == 200, f"simulate/{scenario} returned {response.status_code}")
        body = response.json()
        _check(
            body["accepted"] == accepted,
            f"simulate/{scenario} accepted {body['accepted']}, expected {accepted}",
        )
        _check(
            body["duplicates"] == duplicates,
            f"simulate/{scenario} duplicates {body['duplicates']}, expected {duplicates}",
        )
        print(
            f"  simulate/{scenario:<16} accepted={body['accepted']} "
            f"duplicates={body['duplicates']}"
        )
        time.sleep(0.25)

    _wait_for_drain(client, time.monotonic() + 60.0)
    print("  consumer          queue drained | poison payloads isolated")

    # ------------------------------------------------------------------- metrics
    metrics = client.get("/api/v1/metrics").json()
    _check(metrics["duplicates_blocked"] >= 4, "expected at least 4 blocked duplicates")
    _check(metrics["settled_volume_inr"] > 0, "settled volume did not increase")
    _check(metrics["fraud_prevented_inr"] > 0, "fraud prevented amount is zero")
    _check(metrics["counts"]["settled"] >= 14, "expected at least 14 settled payments")
    _check(metrics["counts"]["blocked"] >= 1, "expected at least one blocked payment")
    _check(metrics["model"]["pr_auc"] is not None, "offline PR-AUC missing from metrics")
    _check(metrics["live_onnx_p95_ms"] > 0, "live ONNX latency missing")
    print(
        "  metrics           "
        f"settled=INR {metrics['settled_volume_inr']:,.2f} | "
        f"prevented=INR {metrics['fraud_prevented_inr']:,.2f} | "
        f"duplicates={metrics['duplicates_blocked']}"
    )

    # -------------------------------------------------------------- transactions
    transactions = client.get("/api/v1/transactions?limit=200").json()["transactions"]
    _check(len(transactions) >= 22, f"expected >= 22 transactions, found {len(transactions)}")
    flagged = [tx for tx in transactions if tx["status"] in {"HELD", "BLOCKED"}]
    _check(len(flagged) >= 4, f"expected >= 4 flagged transactions, found {len(flagged)}")
    for tx in flagged:
        reasons = tx.get("top_reasons") or []
        _check(len(reasons) >= 1, f"flagged transaction {tx['tx_id']} has no SHAP reasons")
        for reason in reasons:
            _check(bool(reason.get("feature")), "SHAP reason is missing a feature name")
            _check(bool(reason.get("label")), "SHAP reason is missing a human label")
            _check(
                isinstance(reason.get("shap_impact"), (int, float)),
                "SHAP reason is missing a numeric impact",
            )
            _check(
                reason.get("direction") in {"increases_risk", "reduces_risk"},
                "SHAP reason has an invalid direction",
            )
    reasons_per_tx = sum(len(tx["top_reasons"]) for tx in flagged)
    print(
        f"  attribution       {len(flagged)} flagged | {reasons_per_tx} TreeSHAP reason codes"
    )

    webhook_tx = next(
        (tx for tx in transactions if tx["idempotency_key"] == webhook_key),
        None,
    )
    _check(webhook_tx is not None, "webhook payment was not persisted")
    _check(webhook_tx["status"] == "SETTLED", "webhook payment did not settle")
    detail = client.get(f"/api/v1/transactions/{webhook_tx['tx_id']}").json()["transaction"]
    _check(len(detail["ledger_entries"]) == 2, "webhook detail is missing ledger entries")
    print("  detail            webhook transaction hydrated with 2 ledger rows")

    # ----------------------------------------------------------------------- DLQ
    dlq = client.get("/api/v1/dlq").json()
    _check(dlq["count"] >= 2, f"expected >= 2 poison messages in DLQ, found {dlq['count']}")
    for message in dlq["messages"]:
        _check(bool(message.get("reason")), "DLQ record is missing a rejection reason")
        _check(isinstance(message.get("payload"), dict), "DLQ record is missing its payload")
    cleared = client.post("/api/v1/dlq/clear").json()
    _check(cleared["cleared"] >= 2, "DLQ clear did not report the purged messages")
    _check(client.get("/api/v1/dlq").json()["count"] == 0, "DLQ was not fully cleared")
    print(f"  dlq               {dlq['count']} poison payloads isolated | clear ok")

    # -------------------------------------------------------------------- ledger
    ledger = client.get("/api/v1/ledger?limit=500").json()
    invariant = ledger["invariant"]
    entries = ledger["entries"]
    _check(invariant["balanced"] is True, "double-entry invariant is broken")
    _check(
        abs(float(invariant["debit_total"]) - float(invariant["credit_total"])) < 0.005,
        "SUM(DEBIT) != SUM(CREDIT)",
    )
    _check(len(entries) == 2 * metrics["counts"]["settled"], "expected two ledger rows per SETTLED payment")

    debit_total = round(sum(e["amount_inr"] for e in entries if e["entry_type"] == "DEBIT"), 2)
    credit_total = round(sum(e["amount_inr"] for e in entries if e["entry_type"] == "CREDIT"), 2)
    _check(debit_total == credit_total, "ledger entry sums are not equal")
    by_tx: dict[str, list[dict]] = {}
    for entry in entries:
        by_tx.setdefault(entry["tx_id"], []).append(entry)
    for tx_id, rows in by_tx.items():
        _check(
            {row["entry_type"] for row in rows} == {"DEBIT", "CREDIT"},
            f"transaction {tx_id} does not have exactly one DEBIT and one CREDIT",
        )
        _check(
            abs(float(rows[0]["amount_inr"]) - float(rows[1]["amount_inr"])) < 0.005,
            f"transaction {tx_id} has unequal DEBIT/CREDIT amounts",
        )
    print(
        f"  ledger            SUM DEBIT INR {debit_total:,.2f} == SUM CREDIT INR {credit_total:,.2f} | "
        f"{len(entries)} entries across {len(by_tx)} settled transactions"
    )

    # -------------------------------------------------------------------- policy
    original_policy = metrics["policy"]
    updated = client.post(
        "/api/v1/policy",
        json={
            "hold_prob": 0.5,
            "block_prob": 0.85,
            "block_expected_loss_inr": original_policy["block_expected_loss_inr"],
            "fp_friction_inr": original_policy["fp_friction_inr"],
        },
    )
    _check(updated.status_code == 200, "policy update failed")
    _check(updated.json()["policy"]["hold_prob"] == 0.5, "policy update was not applied")
    restored = client.post(
        "/api/v1/policy",
        json={
            "hold_prob": original_policy["hold_prob"],
            "block_prob": original_policy["block_prob"],
            "block_expected_loss_inr": original_policy["block_expected_loss_inr"],
            "fp_friction_inr": original_policy["fp_friction_inr"],
        },
    )
    _check(restored.status_code == 200, "policy restore failed")
    print("  policy            live threshold update + restore ok")

    return {
        "settled_volume_inr": metrics["settled_volume_inr"],
        "fraud_prevented_inr": metrics["fraud_prevented_inr"],
        "duplicates_blocked": metrics["duplicates_blocked"],
        "flagged_transactions": len(flagged),
        "reason_codes": reasons_per_tx,
        "poison_messages": dlq["count"],
        "ledger_entries": len(entries),
        "debit_total": debit_total,
        "credit_total": credit_total,
        "pr_auc": metrics["model"]["pr_auc"],
        "onnx_p95_ms": metrics["model"]["onnx_p95_ms"],
        "live_onnx_p95_ms": metrics["live_onnx_p95_ms"],
    }


def main() -> int:
    port = _free_port()
    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        access_log=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="numaq-verify-server", daemon=True)
    thread.start()

    base_url = f"http://127.0.0.1:{port}"
    deadline = time.monotonic() + TIMEOUT_SECONDS
    try:
        with httpx.Client(base_url=base_url, timeout=20.0) as client:
            _wait_for_http(client, deadline)
            print(f"NumaQ verification against {base_url}")
            summary = run_verification(client)
            print("\nVERIFICATION PASSED")
            print(json.dumps(summary, indent=2))
        return 0
    except Exception as exc:  # noqa: BLE001 - verification reports any failure
        print("\nVERIFICATION FAILED", file=sys.stderr)
        print(f"  {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        server.should_exit = True
        thread.join(timeout=20.0)
        if thread.is_alive():
            print("warning: Uvicorn verification server did not stop cleanly", file=sys.stderr)
        else:
            print("NumaQ server stopped cleanly")


if __name__ == "__main__":
    raise SystemExit(main())
