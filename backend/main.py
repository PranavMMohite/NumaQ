"""NumaQ FastAPI service, WebSocket hub and demo control plane."""

from __future__ import annotations

import asyncio
import logging
import math
import random
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import numpy as np
from fastapi import (
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.broker import PaymentBroker
from backend.cache import FeatureCache
from backend.config import Settings, get_settings
from backend.inference import FraudInference
from backend.schemas import ApiMessage, PaymentWebhook, PolicyUpdate, SimulateResponse
from backend.storage import LedgerStore
from backend.worker import PaymentProcessor

settings: Settings = get_settings()
logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
)
logger = logging.getLogger("numaq.api")
IST = timezone(timedelta(hours=5, minutes=30))


# --------------------------------------------------------------------------- WebSocket
class WebSocketHub:
    def __init__(self) -> None:
        self.clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self.clients.add(websocket)

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self.clients.discard(websocket)

    async def broadcast(self, event: dict[str, Any]) -> None:
        async with self._lock:
            clients = list(self.clients)
        dead: list[WebSocket] = []
        for client in clients:
            try:
                await client.send_json(event)
            except Exception:  # noqa: BLE001
                dead.append(client)
        if dead:
            async with self._lock:
                for client in dead:
                    self.clients.discard(client)

    @property
    def count(self) -> int:
        return len(self.clients)


class RuntimeMetrics:
    def __init__(self) -> None:
        self.duplicates_blocked = 0
        self.accepted = 0
        self.poison_published = 0

    def record_duplicate(self, _key: str = "") -> None:
        self.duplicates_blocked += 1

    def record_duplicate_from_worker(self, key: str) -> None:
        self.duplicates_blocked += 1


hub = WebSocketHub()
runtime_metrics = RuntimeMetrics()


# --------------------------------------------------------------------------- helpers
def _benford_kl(amounts: list[float]) -> float:
    digits: list[int] = []
    for amount in amounts:
        if not math.isfinite(amount) or amount < 1:
            continue
        first = int(str(int(abs(amount)))[0])
        if 1 <= first <= 9:
            digits.append(first)
    if not digits:
        return 0.0
    counts = np.bincount(np.asarray(digits), minlength=10)[1:10].astype(np.float64)
    observed = counts / counts.sum()
    expected = np.log10(1.0 + 1.0 / np.arange(1, 10, dtype=np.float64))
    mask = observed > 0
    return float(np.sum(observed[mask] * np.log(observed[mask] / expected[mask])))


def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    return float(np.percentile(np.asarray(values, dtype=np.float64), 95))


def _policy_projection(risk_rows: list[dict[str, Any]], policy: dict[str, float]) -> dict[str, Any]:
    held = 0
    blocked = 0
    expected_loss_prevented = 0.0
    exposure = 0.0
    for row in risk_rows:
        probability = float(row.get("fraud_prob") or 0.0)
        amount = float(row.get("amount_inr") or 0.0)
        expected_loss = probability * amount
        if (
            probability >= policy["block_prob"]
            or expected_loss >= policy["block_expected_loss_inr"]
        ):
            blocked += 1
            expected_loss_prevented += expected_loss
            exposure += amount
        elif probability >= policy["hold_prob"]:
            held += 1
            expected_loss_prevented += expected_loss
            exposure += amount
    flagged = held + blocked
    return {
        "sample_size": len(risk_rows),
        "projected_held": held,
        "projected_blocked": blocked,
        "projected_flagged": flagged,
        "projected_flag_rate": round(flagged / len(risk_rows), 4) if risk_rows else 0.0,
        "projected_friction_inr": round(flagged * policy["fp_friction_inr"], 2),
        "projected_expected_loss_prevented_inr": round(expected_loss_prevented, 2),
        "projected_flagged_exposure_inr": round(exposure, 2),
    }


def _profiles(state: Any) -> list[dict[str, Any]]:
    meta = state["inference"].meta or {}
    profiles = meta.get("demo_profiles") or []
    if profiles:
        return profiles
    return [
        {
            "vpa": vpa,
            "persona": "Unknown",
            "home_city": "MUMBAI",
            "home_device": f"dev_{idx:04d}",
            "typical_amount": 1000.0,
        }
        for idx, vpa in enumerate(meta.get("sample_vpas") or [])
    ]


def _pick_profile(
    profiles: list[dict[str, Any]], persona: str | None = None, exclude: set[str] | None = None
) -> dict[str, Any]:
    exclude = exclude or set()
    pool = [
        p
        for p in profiles
        if p["vpa"] not in exclude and (persona is None or p.get("persona") == persona)
    ]
    if not pool:
        pool = [p for p in profiles if p["vpa"] not in exclude] or profiles
    if not pool:
        raise HTTPException(status_code=503, detail="No demo VPA profiles available")
    return random.choice(pool)


async def _accept_payment(
    state: Any,
    payload: dict[str, Any],
    idempotency_key: str,
    source: str,
) -> tuple[int, dict[str, Any]]:
    """Idempotency claim + queue publish, shared by webhook and simulators."""
    claimed = await asyncio.to_thread(
        state["cache"].claim_idempotency_key, idempotency_key, 3600
    )
    if not claimed:
        runtime_metrics.duplicates_blocked += 1
        await hub.broadcast(
            {
                "type": "DUPLICATE_BLOCKED",
                "data": {
                    "idempotency_key": idempotency_key,
                    "source": source,
                    "sender_vpa": payload.get("sender_vpa"),
                    "duplicates_blocked": runtime_metrics.duplicates_blocked,
                },
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        return 200, {
            "status": "duplicate_ignored",
            "idempotency_key": idempotency_key,
            "detail": "Idempotency-Key already claimed; payment was not re-queued.",
        }

    queued_payload = dict(payload)
    queued_payload["idempotency_key"] = idempotency_key
    try:
        await state["broker"].publish(queued_payload)
    except Exception as exc:  # noqa: BLE001
        await asyncio.to_thread(state["cache"].release_idempotency_key, idempotency_key)
        logger.error("Queue publish failed: %s", exc)
        raise HTTPException(status_code=503, detail="Payment queue unavailable") from exc
    runtime_metrics.accepted += 1
    return 202, {
        "status": "accepted",
        "idempotency_key": idempotency_key,
        "broker_mode": state["broker"].mode,
    }


def _webhook_payload(payment: PaymentWebhook) -> dict[str, Any]:
    return payment.model_dump(mode="json", exclude={"idempotency_key"})


def _prime_profile(state: Any, profile: dict[str, Any], attack_ts: float, seed: str) -> None:
    rng = random.Random(seed)
    typical = max(float(profile["typical_amount"]), 60.0)
    amounts = [round(typical * math.exp(rng.gauss(0.0, 0.22)), 2) for _ in range(8)]
    timestamps = [attack_ts - (10.0 - idx) * 3_600.0 for idx in range(8)]
    state["cache"].prime_vpa_history(
        sender_vpa=profile["vpa"],
        amounts=amounts,
        timestamps=timestamps,
        city_code=profile["home_city"],
        device_id=profile["home_device"],
    )


# --------------------------------------------------------------------------- lifespan
@asynccontextmanager
async def lifespan(app: FastAPI):
    state = {
        "settings": settings,
        "storage": None,
        "cache": None,
        "inference": None,
        "broker": None,
        "processor": None,
    }

    storage = LedgerStore(settings.database_url, settings.sqlite_path)
    cache = FeatureCache(settings.redis_url)
    inference = FraudInference(
        settings.model_dir,
        {
            "hold_prob": settings.hold_prob,
            "block_prob": settings.block_prob,
            "block_expected_loss_inr": settings.block_expected_loss_inr,
            "fp_friction_inr": settings.fp_friction_inr,
        },
    )
    broker = PaymentBroker(settings.rabbitmq_url, prefetch=settings.worker_prefetch)
    broker.set_event_callback(hub.broadcast)
    processor = PaymentProcessor(
        storage=storage,
        cache=cache,
        inference=inference,
        event_callback=hub.broadcast,
        duplicate_callback=runtime_metrics.record_duplicate_from_worker,
    )

    state.update(
        {
            "storage": storage,
            "cache": cache,
            "inference": inference,
            "broker": broker,
            "processor": processor,
        }
    )
    app.state.ctx = state
    await broker.start(processor.process)

    logger.info(
        "NumaQ ready | postgres=%s redis=%s rabbitmq=%s model=%s",
        storage.mode,
        cache.mode,
        broker.mode,
        inference.model_loaded,
    )
    await hub.broadcast(
        {
            "type": "system",
            "data": {
                "status": "ready",
                "postgres": storage.mode,
                "redis": cache.mode,
                "rabbitmq": broker.mode,
                "model_loaded": inference.model_loaded,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    try:
        yield
    finally:
        await broker.stop()
        cache.close()
        storage.close()
        logger.info("NumaQ shutdown complete")


app = FastAPI(
    title="NumaQ",
    version="1.0.0",
    description=(
        "Event-driven Indian UPI settlement, reconciliation and quantitative risk engine. "
        "FastAPI + PostgreSQL/SQLite + Redis/in-memory + RabbitMQ/in-process + ONNX."
    ),
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# --------------------------------------------------------------------------- system
@app.get("/api/v1/health")
async def health(request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    inference: FraudInference = state["inference"]
    broker: PaymentBroker = state["broker"]
    return {
        "status": "ok",
        "service": "numaq",
        "mode": {
            "postgres": state["storage"].mode,
            "redis": state["cache"].mode,
            "rabbitmq": broker.mode,
        },
        "model_loaded": inference.model_loaded,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "model": inference.health(),
        "websocket_clients": hub.count,
        "queue": await broker.get_stats(),
    }


# --------------------------------------------------------------------------- webhook
@app.post("/api/v1/webhooks/payment", status_code=202)
async def ingest_payment(
    payment: PaymentWebhook,
    request: Request,
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        min_length=8,
        max_length=160,
        description="Client-supplied idempotency key. Replays return 200 duplicate_ignored.",
    ),
) -> Response:
    state = request.app.state.ctx
    if not idempotency_key.strip():
        raise HTTPException(status_code=422, detail="Idempotency-Key is required")
    status_code, body = await _accept_payment(
        state, _webhook_payload(payment), idempotency_key.strip(), source="webhook"
    )
    return JSONResponse(status_code=status_code, content=body)


# --------------------------------------------------------------------------- reads
@app.get("/api/v1/transactions")
async def transactions(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    status: str | None = Query(default=None),
) -> dict[str, Any]:
    state = request.app.state.ctx
    allowed = {"SETTLED", "HELD", "BLOCKED", "DLQ"}
    if status is not None:
        status = status.upper()
        if status not in allowed:
            raise HTTPException(status_code=422, detail=f"status must be one of {sorted(allowed)}")
    rows = await asyncio.to_thread(state["storage"].list_transactions, limit, status)
    return {"transactions": rows, "count": len(rows), "limit": limit}


@app.get("/api/v1/transactions/{tx_id}")
async def transaction_detail(tx_id: str, request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    row = await asyncio.to_thread(state["storage"].get_transaction, tx_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return {"transaction": row}


@app.get("/api/v1/ledger")
async def ledger(
    request: Request, limit: int = Query(default=50, ge=1, le=500)
) -> dict[str, Any]:
    state = request.app.state.ctx
    entries, invariant = await asyncio.gather(
        asyncio.to_thread(state["storage"].list_ledger, limit),
        asyncio.to_thread(state["storage"].ledger_invariant),
    )
    return {
        "entries": entries,
        "count": len(entries),
        "invariant": invariant,
        "checked_at": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/api/v1/dlq")
async def dlq(request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    broker: PaymentBroker = state["broker"]
    stats = await broker.get_stats()
    messages = broker.dlq_messages()
    return {
        "messages": messages,
        "count": len(messages),
        "queue": stats,
        "retry_endpoint": "POST /api/v1/dlq/retry",
        "clear_endpoint": "POST /api/v1/dlq/clear",
    }


@app.post("/api/v1/dlq/clear")
async def clear_dlq(request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    broker: PaymentBroker = state["broker"]
    cleared = await broker.clear_dlq()
    await hub.broadcast(
        {
            "type": "dlq_cleared",
            "data": {"cleared": cleared},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    return {"status": "cleared", "cleared": cleared}


@app.post("/api/v1/dlq/retry")
async def retry_dlq(request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    broker: PaymentBroker = state["broker"]
    retried, cleared = await broker.retry_dlq()
    await hub.broadcast(
        {
            "type": "dlq_retried",
            "data": {"retried": retried, "cleared": cleared},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    return {"status": "retried", "retried": retried, "cleared": cleared}


# --------------------------------------------------------------------------- metrics
@app.get("/api/v1/metrics")
async def metrics(request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    storage: LedgerStore = state["storage"]
    inference: FraudInference = state["inference"]
    broker: PaymentBroker = state["broker"]

    summary, invariant, broker_stats, amounts, latencies, risk_rows = await asyncio.gather(
        asyncio.to_thread(storage.summary),
        asyncio.to_thread(storage.ledger_invariant),
        broker.get_stats(),
        asyncio.to_thread(storage.recent_amounts, 300),
        asyncio.to_thread(storage.recent_inference_ms, 300),
        asyncio.to_thread(storage.recent_risk_rows, 500),
    )
    policy = inference.get_policy()
    offline_meta = inference.meta
    offline_metrics = offline_meta.get("metrics", {})
    offline_benchmark = offline_meta.get("benchmark", {})
    counts = {
        "settled": summary["status_counts"]["SETTLED"],
        "held": summary["status_counts"]["HELD"],
        "blocked": summary["status_counts"]["BLOCKED"],
        "dlq": int(broker_stats.get("dlq_count", 0)),
    }
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "settled_volume_inr": summary["settled_volume_inr"],
        "fraud_prevented_inr": summary["fraud_prevented_inr"],
        "expected_loss_prevented_inr": summary["expected_loss_prevented_inr"],
        "duplicates_blocked": runtime_metrics.duplicates_blocked,
        "total_transactions": summary["total_transactions"],
        "status_counts": summary["status_counts"],
        "counts": counts,
        "volume_by_status_inr": summary["volume_by_status_inr"],
        "ledger": invariant,
        "queue": broker_stats,
        "benford_kl": round(_benford_kl(amounts), 8),
        "benford_sample_size": len(amounts),
        "live_onnx_p95_ms": round(_p95(latencies), 4),
        "live_onnx_p50_ms": round(float(np.percentile(latencies, 50)), 4) if latencies else 0.0,
        "latency_sample_size": len(latencies),
        "policy": policy,
        "policy_projection": _policy_projection(risk_rows, policy),
        "model": {
            "loaded": inference.model_loaded,
            "pr_auc": offline_metrics.get("pr_auc"),
            "roc_auc": offline_metrics.get("roc_auc"),
            "onnx_p95_ms": offline_benchmark.get("onnx_p95_ms"),
            "onnx_p50_ms": offline_benchmark.get("onnx_p50_ms"),
            "lightgbm_p95_ms": offline_benchmark.get("lightgbm_p95_ms"),
            "speedup_p95": offline_benchmark.get("speedup_p95"),
        },
        "offline": {
            "metrics": offline_metrics,
            "benchmark": offline_benchmark,
            "calibration_metrics": offline_meta.get("calibration_metrics", {}),
            "split": offline_meta.get("split", {}),
            "dataset": offline_meta.get("dataset", {}),
            "calibration": offline_meta.get("calibration", {}),
        },
        "accepted_this_process": runtime_metrics.accepted,
    }


# --------------------------------------------------------------------------- policy
@app.get("/api/v1/policy")
async def get_policy(request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    inference: FraudInference = state["inference"]
    policy = inference.get_policy()
    rows = await asyncio.to_thread(state["storage"].recent_risk_rows, 500)
    return {"policy": policy, "impact": _policy_projection(rows, policy)}


@app.post("/api/v1/policy")
async def update_policy(update: PolicyUpdate, request: Request) -> dict[str, Any]:
    state = request.app.state.ctx
    inference: FraudInference = state["inference"]
    try:
        policy = inference.set_policy(
            hold_prob=update.hold_prob,
            block_prob=update.block_prob,
            block_expected_loss_inr=update.block_expected_loss_inr,
            fp_friction_inr=update.fp_friction_inr,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    rows = await asyncio.to_thread(state["storage"].recent_risk_rows, 500)
    projection = _policy_projection(rows, policy)
    await hub.broadcast(
        {
            "type": "policy_updated",
            "data": {"policy": policy, "impact": projection},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    return {"policy": policy, "impact": projection}


# --------------------------------------------------------------------------- simulations
@app.post("/api/v1/simulate/{scenario}", response_model=SimulateResponse)
async def simulate(scenario: str, request: Request) -> SimulateResponse:
    state = request.app.state.ctx
    profiles = _profiles(state)
    if not profiles:
        raise HTTPException(status_code=503, detail="Demo profiles unavailable; train the model first")
    now = datetime.now(timezone.utc)
    now_ts = now.timestamp()
    accepted = 0
    duplicates = 0

    if scenario == "normal":
        for idx in range(12):
            sender = _pick_profile(profiles)
            receiver = _pick_profile(profiles, exclude={sender["vpa"]})
            typical = float(sender["typical_amount"])
            amount = round(
                max(10.0, min(9_500.0, typical * math.exp(random.gauss(0.0, 0.40)))), 2
            )
            payment = PaymentWebhook(
                sender_vpa=sender["vpa"],
                receiver_vpa=receiver["vpa"],
                amount_inr=amount,
                city_code=sender["home_city"],
                device_id=sender["home_device"],
                timestamp=now,
                narration="Demo normal UPI payment",
            )
            code, _ = await _accept_payment(
                state,
                _webhook_payload(payment),
                f"sim-normal-{uuid.uuid4().hex}",
                "simulate:normal",
            )
            accepted += int(code == 202)
            duplicates += int(code == 200)
        return SimulateResponse(
            scenario=scenario,
            accepted=accepted,
            duplicates=duplicates,
            detail="12 realistic UPI payments queued through the production webhook path.",
        )

    if scenario == "fraud_burst":
        student = _pick_profile(profiles, persona="Student")
        salaried_a = _pick_profile(profiles, persona="Salaried")
        salaried_b = _pick_profile(
            profiles, persona="Salaried", exclude={salaried_a["vpa"]}
        )
        msme = _pick_profile(profiles, persona="MSME Merchant")
        seed = uuid.uuid4().hex

        # Anchor the whole attack at 07:15 IST yesterday. This is deterministic
        # for the demo and sits inside a high-signal diurnal window, so every
        # archetype is scored exactly as intended regardless of wall-clock time.
        now_ist = now.astimezone(IST)
        attack_ist = (now_ist - timedelta(days=1)).replace(
            hour=7, minute=15, second=0, microsecond=0
        )
        if attack_ist > now_ist:
            attack_ist -= timedelta(days=1)
        attack_ts = attack_ist.timestamp()

        # Four VPA-testing micro transactions in a rapid sequence.
        _prime_profile(state, student, attack_ts - 4 * 3600, seed + "-card")
        for offset, amount in enumerate((49.0, 79.0, 120.0, 45.0)):
            receiver = _pick_profile(profiles, exclude={student["vpa"]})
            payment = PaymentWebhook(
                sender_vpa=student["vpa"],
                receiver_vpa=receiver["vpa"],
                amount_inr=amount,
                city_code=student["home_city"],
                device_id=f"dev_bot_{uuid.uuid4().hex[:10]}",
                timestamp=attack_ist + timedelta(seconds=offset * 2),
                narration="VPA testing burst",
            )
            code, _ = await _accept_payment(
                state,
                _webhook_payload(payment),
                f"sim-fraud-card-{seed}-{offset}",
                "simulate:fraud_burst",
            )
            accepted += int(code == 202)
            duplicates += int(code == 200)

        # Two ATO transfers: new device, city jump, high value.
        for idx, (profile, amount) in enumerate(
            ((salaried_a, 78_500.0), (salaried_b, 94_000.0))
        ):
            _prime_profile(state, profile, attack_ts, seed + f"-ato-{idx}")
            receiver = _pick_profile(profiles, exclude={profile["vpa"]})
            alt_city = random.choice(
                [c for c in ["MUMBAI", "DELHI", "BENGALURU", "HYDERABAD", "PUNE"] if c != profile["home_city"]]
            )
            payment = PaymentWebhook(
                sender_vpa=profile["vpa"],
                receiver_vpa=receiver["vpa"],
                amount_inr=amount,
                city_code=alt_city,
                device_id=f"dev_ato_{uuid.uuid4().hex[:10]}",
                timestamp=attack_ist,
                narration="Account takeover high-value cross-city transfer",
            )
            code, _ = await _accept_payment(
                state,
                _webhook_payload(payment),
                f"sim-fraud-ato-{seed}-{idx}",
                "simulate:fraud_burst",
            )
            accepted += int(code == 202)
            duplicates += int(code == 200)

        # Two structuring transfers just below reporting thresholds.
        _prime_profile(state, msme, attack_ts - 4 * 3600, seed + "-struct")
        for idx, amount in enumerate((49_200.0, 99_150.0)):
            receiver = _pick_profile(profiles, exclude={msme["vpa"]})
            payment = PaymentWebhook(
                sender_vpa=msme["vpa"],
                receiver_vpa=receiver["vpa"],
                amount_inr=amount,
                city_code=msme["home_city"],
                device_id=msme["home_device"],
                timestamp=attack_ist + timedelta(seconds=(idx + 1) * 3),
                narration="Structured transfer below threshold",
            )
            code, _ = await _accept_payment(
                state,
                _webhook_payload(payment),
                f"sim-fraud-struct-{seed}-{idx}",
                "simulate:fraud_burst",
            )
            accepted += int(code == 202)
            duplicates += int(code == 200)
        return SimulateResponse(
            scenario=scenario,
            accepted=accepted,
            duplicates=duplicates,
            detail=(
                "8 attack transactions queued: 4 VPA-testing micro payments, 2 ATO "
                "cross-city transfers, 2 near-threshold structuring transfers."
            ),
        )

    if scenario == "duplicate_replay":
        sender = _pick_profile(profiles)
        receiver = _pick_profile(profiles, exclude={sender["vpa"]})
        key = f"sim-duplicate-{uuid.uuid4().hex}"
        payment = PaymentWebhook(
            sender_vpa=sender["vpa"],
            receiver_vpa=receiver["vpa"],
            amount_inr=1_250.0,
            city_code=sender["home_city"],
            device_id=sender["home_device"],
            timestamp=now,
            narration="Duplicate replay demo",
        )
        for _ in range(5):
            code, _ = await _accept_payment(
                state,
                _webhook_payload(payment),
                key,
                "simulate:duplicate_replay",
            )
            accepted += int(code == 202)
            duplicates += int(code == 200)
        return SimulateResponse(
            scenario=scenario,
            accepted=accepted,
            duplicates=duplicates,
            detail=(
                "One payment plus 4 byte-identical replays used the same Idempotency-Key; "
                "only the first entered the queue."
            ),
        )

    if scenario == "poison_dlq":
        poison_payloads = [
            {
                "idempotency_key": f"sim-poison-{uuid.uuid4().hex}",
                "sender_vpa": "poison.negative@okhdfcbank",
                "receiver_vpa": "merchant.demo@okicici",
                "amount_inr": -500.0,
                "city_code": "MUMBAI",
                "device_id": "dev_poison_1",
            },
            {
                "idempotency_key": f"sim-poison-{uuid.uuid4().hex}",
                "sender_vpa": "poison.missing@okhdfcbank",
                "amount_inr": 250.0,
            },
        ]
        for payload in poison_payloads:
            await state["broker"].publish(payload)
            runtime_metrics.poison_published += 1
        return SimulateResponse(
            scenario=scenario,
            accepted=len(poison_payloads),
            duplicates=0,
            detail="2 malformed payloads queued; the worker will isolate them in payments.dlq.",
        )

    raise HTTPException(
        status_code=404,
        detail="Unknown scenario. Use normal, fraud_burst, duplicate_replay or poison_dlq.",
    )


# --------------------------------------------------------------------------- websocket
@app.websocket("/ws/events")
async def websocket_events(websocket: WebSocket) -> None:
    await hub.connect(websocket)
    await websocket.send_json(
        {
            "type": "connected",
            "data": {
                "service": "numaq",
                "postgres": websocket.app.state.ctx["storage"].mode,
                "redis": websocket.app.state.ctx["cache"].mode,
                "rabbitmq": websocket.app.state.ctx["broker"].mode,
                "clients": hub.count,
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    try:
        while True:
            message = await websocket.receive_text()
            if message.strip().lower() in {"ping", "keepalive"}:
                await websocket.send_json(
                    {
                        "type": "pong",
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                )
    except WebSocketDisconnect:
        await hub.disconnect(websocket)
    except Exception:  # noqa: BLE001
        await hub.disconnect(websocket)


# --------------------------------------------------------------------------- static SPA
@app.get("/favicon.ico", include_in_schema=False)
async def favicon() -> Response:
    return Response(status_code=204)


FRONTEND_DIST = settings.frontend_dist
if FRONTEND_DIST.exists() and (FRONTEND_DIST / "index.html").exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIST), html=True), name="frontend")
    logger.info("Serving React frontend from %s", FRONTEND_DIST)
else:
    @app.get("/")
    async def service_root() -> dict[str, Any]:
        return {
            "service": "NumaQ",
            "status": "ready",
            "frontend": "not built; run npm install && npm run build in frontend/",
            "docs": "/docs",
            "health": "/api/v1/health",
        }
