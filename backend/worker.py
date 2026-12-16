"""Reusable payment processor and standalone worker entrypoint."""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import uuid
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from pydantic import ValidationError

from backend.cache import FeatureCache
from backend.config import get_settings
from backend.inference import FraudInference, ModelUnavailableError
from backend.schemas import PaymentWebhook
from backend.storage import (
    DuplicateTransactionError,
    InsufficientFundsError,
    LedgerStore,
)

logger = logging.getLogger("numaq.worker")

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


class PaymentProcessor:
    """Validates, scores, decides and settles one queued UPI payment.

    The processor is deliberately transport agnostic: FastAPI's fallback queue,
    a RabbitMQ consumer thread and the standalone worker all invoke the same
    coroutine.
    """

    def __init__(
        self,
        storage: LedgerStore,
        cache: FeatureCache,
        inference: FraudInference,
        event_callback: EventCallback | None = None,
        duplicate_callback: Callable[[str], None] | None = None,
    ):
        self.storage = storage
        self.cache = cache
        self.inference = inference
        self.event_callback = event_callback
        self.duplicate_callback = duplicate_callback

    async def process(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        try:
            payment = PaymentWebhook.model_validate(payload)
        except ValidationError as exc:
            compact = "; ".join(
                f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}"
                for err in exc.errors()[:5]
            )
            raise ValueError(f"payment schema validation failed: {compact}") from exc
        if not payment.idempotency_key:
            raise ValueError("idempotency_key is required on the queue payload")

        event_ts = (payment.timestamp or datetime.now(timezone.utc)).timestamp()

        def _score_sync() -> tuple[dict[str, float], dict[str, Any]]:
            features = self.cache.get_and_update_vpa_features(
                sender_vpa=payment.sender_vpa,
                amount=payment.amount_inr,
                city_code=payment.city_code,
                ts=event_ts,
                device_id=payment.device_id,
            )
            result = self.inference.score(features)
            return features, result

        try:
            features, result = await asyncio.to_thread(_score_sync)
        except ModelUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"feature/inference stage failed: {exc}") from exc

        tx_id = f"txn_{uuid.uuid4().hex[:20]}"
        created_at = datetime.now(timezone.utc)
        tx = {
            "tx_id": tx_id,
            "idempotency_key": payment.idempotency_key,
            "sender_vpa": payment.sender_vpa,
            "receiver_vpa": payment.receiver_vpa,
            "amount_inr": float(payment.amount_inr),
            "city_code": payment.city_code,
            "is_new_device": bool(features.get("is_new_device", 0.0) >= 0.5),
            "status": result["decision"],
            "fraud_prob": float(result["fraud_prob"]),
            "expected_loss_inr": float(result["expected_loss_inr"]),
            "inference_ms": float(result["inference_ms"]),
            "zscore": float(features.get("amount_zscore", 0.0)),
            "top_reasons": result["top_reasons"],
            "created_at": created_at,
        }
        if not tx["top_reasons"] and tx["status"] in {"HELD", "BLOCKED"}:
            tx["top_reasons"] = [
                {
                    "feature": "calibrated_fraud_prob",
                    "label": "Calibrated fraud probability",
                    "value": round(tx["fraud_prob"], 6),
                    "shap_impact": 0.0,
                    "direction": "increases_risk",
                    "explainer": "risk_policy",
                }
            ]

        try:
            if tx["status"] == "SETTLED":
                record = await asyncio.to_thread(self.storage.settle_transaction, tx)
            else:
                record = await asyncio.to_thread(self.storage.record_transaction, tx)
        except InsufficientFundsError as exc:
            logger.warning("Insufficient funds; holding transaction: %s", exc)
            tx["status"] = "HELD"
            tx["top_reasons"] = [
                {
                    "feature": "sender_balance",
                    "label": "Insufficient sender balance",
                    "value": tx["amount_inr"],
                    "shap_impact": 0.0,
                    "direction": "increases_risk",
                    "explainer": "ledger_policy",
                }
            ]
            record = await asyncio.to_thread(self.storage.record_transaction, tx)
        except DuplicateTransactionError:
            logger.warning("DB-level duplicate blocked for key %s", payment.idempotency_key)
            if self.duplicate_callback is not None:
                self.duplicate_callback(payment.idempotency_key)
            await self._emit(
                {
                    "type": "DUPLICATE_BLOCKED",
                    "data": {
                        "idempotency_key": payment.idempotency_key,
                        "stage": "database",
                        "sender_vpa": payment.sender_vpa,
                    },
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )
            return None

        await self._emit(
            {
                "type": "transaction",
                "data": record,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )
        return record

    async def _emit(self, event: dict[str, Any]) -> None:
        if self.event_callback is None:
            return
        try:
            await self.event_callback(event)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Event broadcast failed: %s", exc)


async def standalone_worker() -> None:
    settings = get_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    )
    from backend.broker import PaymentBroker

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

    async def log_event(event: dict[str, Any]) -> None:
        payload = event.get("data", {})
        print(
            json.dumps(
                {
                    "event": event.get("type"),
                    "tx_id": payload.get("tx_id"),
                    "status": payload.get("status"),
                    "fraud_prob": payload.get("fraud_prob"),
                    "inference_ms": payload.get("inference_ms"),
                },
                default=str,
            ),
            flush=True,
        )

    processor = PaymentProcessor(
        storage=storage,
        cache=cache,
        inference=inference,
        event_callback=log_event,
    )
    if not inference.model_loaded:
        logger.error("Worker starting without a loaded model; payments will be routed to DLQ")

    stop_event = asyncio.Event()

    def _request_stop() -> None:
        stop_event.set()

    try:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _request_stop)
            except (NotImplementedError, RuntimeError):
                pass
    except Exception:  # noqa: BLE001
        pass

    await broker.start(processor.process)
    print(
        f"NumaQ worker started | postgres={storage.mode} redis={cache.mode} "
        f"rabbitmq={broker.mode} model={inference.model_loaded}",
        flush=True,
    )
    try:
        await stop_event.wait()
    except asyncio.CancelledError:
        pass
    finally:
        await broker.stop()
        cache.close()
        storage.close()
        print("NumaQ worker stopped cleanly", flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(standalone_worker())
    except KeyboardInterrupt:
        pass
