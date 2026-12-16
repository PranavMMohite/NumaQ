"""Payment event broker with RabbitMQ and an in-process fallback.

RabbitMQ topology
-----------------
payments.incoming  (durable)
  x-dead-letter-exchange    = payments.dlx
  x-dead-letter-routing-key = payments.dlq
payments.dlx       (direct, durable)
payments.dlq       (durable)

Malformed/poison payloads are NACKed without requeue, so RabbitMQ routes them to
the DLQ while the consumer continues. The fallback mirrors this behaviour with
an asyncio.Queue and a bounded DLQ record list.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

logger = logging.getLogger("numaq.broker")

Handler = Callable[[dict[str, Any]], Awaitable[Any]]
EventCallback = Callable[[dict[str, Any]], Awaitable[None]]

QUEUE_NAME = "payments.incoming"
DLQ_NAME = "payments.dlq"
DLX_NAME = "payments.dlx"


class BrokerUnavailableError(RuntimeError):
    """Raised when the cloud broker cannot accept a publish."""


class PaymentBroker:
    def __init__(self, rabbitmq_url: str, prefetch: int = 16):
        self.url = (rabbitmq_url or "").strip()
        self.prefetch = max(1, int(prefetch))
        self.mode = "local-fallback"
        self.backend = "memory"
        self.queue_name = QUEUE_NAME
        self.dlq_name = DLQ_NAME
        self.dlx_name = DLX_NAME
        self._handler: Handler | None = None
        self._event_callback: EventCallback | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._local_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._local_worker_task: asyncio.Task[Any] | None = None
        self._dlq_records: deque[dict[str, Any]] = deque(maxlen=500)
        self._stop_event = threading.Event()
        self._consumer_thread: threading.Thread | None = None
        self._consumer_connection = None
        self._producer_connection = None
        self._producer_channel = None
        self._producer_lock = threading.Lock()
        self._last_stats = {
            "queue_depth": 0,
            "dlq_count": 0,
            "stats_error": None,
        }
        self._closed = False

        if self.url:
            try:
                self._probe_rabbit()
            except Exception as exc:  # noqa: BLE001 - intentional fallback
                logger.warning("RabbitMQ unavailable (%s); using in-process queue", exc)
                self.mode = "local-fallback"
                self.backend = "memory"

        logger.info("PaymentBroker mode: %s", self.mode)

    # --------------------------------------------------------------- lifecycle
    def _parameters(self):
        import pika

        params = pika.URLParameters(self.url)
        params.connection_attempts = 3
        params.retry_delay = 1
        params.socket_timeout = 5
        params.blocked_connection_timeout = 15
        params.heartbeat = 60
        params.client_properties = {
            "connection_name": "numaq",
            "product": "NumaQ",
        }
        return params

    def _declare_topology(self, channel: Any) -> None:
        channel.exchange_declare(
            exchange=DLX_NAME, exchange_type="direct", durable=True
        )
        channel.queue_declare(queue=DLQ_NAME, durable=True)
        channel.queue_bind(queue=DLQ_NAME, exchange=DLX_NAME, routing_key=DLQ_NAME)
        channel.queue_declare(
            queue=QUEUE_NAME,
            durable=True,
            arguments={
                "x-dead-letter-exchange": DLX_NAME,
                "x-dead-letter-routing-key": DLQ_NAME,
            },
        )

    def _probe_rabbit(self) -> None:
        import pika

        conn = pika.BlockingConnection(self._parameters())
        try:
            channel = conn.channel()
            self._declare_topology(channel)
        finally:
            conn.close()
        self.mode = "cloud"
        self.backend = "rabbitmq"
        logger.info("PaymentBroker connected to RabbitMQ")

    def set_event_callback(self, callback: EventCallback | None) -> None:
        self._event_callback = callback

    async def start(self, handler: Handler) -> None:
        self._handler = handler
        self._loop = asyncio.get_running_loop()
        self._stop_event.clear()
        if self.backend == "rabbitmq":
            self._consumer_thread = threading.Thread(
                target=self._rabbit_consumer_loop,
                name="numaq-rabbit-consumer",
                daemon=True,
            )
            self._consumer_thread.start()
            logger.info("RabbitMQ consumer thread started")
        else:
            self._local_worker_task = asyncio.create_task(
                self._local_consumer_loop(), name="numaq-local-consumer"
            )
            logger.info("In-process payment consumer started")

    async def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._stop_event.set()
        if self._local_worker_task is not None:
            self._local_worker_task.cancel()
            try:
                await self._local_worker_task
            except asyncio.CancelledError:
                pass
            self._local_worker_task = None
        if self._consumer_connection is not None:
            try:
                self._consumer_connection.add_callback_threadsafe(
                    self._consumer_connection.close
                )
            except Exception:  # noqa: BLE001
                pass
        if self._consumer_thread is not None:
            self._consumer_thread.join(timeout=6)
            self._consumer_thread = None
        with self._producer_lock:
            self._close_producer_locked()

    # ---------------------------------------------------------------- publish
    async def publish(self, payload: dict[str, Any]) -> None:
        if self.backend == "rabbitmq":
            await asyncio.to_thread(self._rabbit_publish, payload)
            return
        await self._local_queue.put(payload)

    def _close_producer_locked(self) -> None:
        if self._producer_connection is not None:
            try:
                if self._producer_connection.is_open:
                    self._producer_connection.close()
            except Exception:  # noqa: BLE001
                pass
        self._producer_connection = None
        self._producer_channel = None

    def _ensure_producer_locked(self) -> Any:
        import pika

        if (
            self._producer_connection is not None
            and self._producer_connection.is_open
            and self._producer_channel is not None
            and self._producer_channel.is_open
        ):
            return self._producer_channel
        self._close_producer_locked()
        conn = pika.BlockingConnection(self._parameters())
        channel = conn.channel()
        self._declare_topology(channel)
        channel.confirm_delivery()
        self._producer_connection = conn
        self._producer_channel = channel
        return channel

    def _rabbit_publish(self, payload: dict[str, Any]) -> None:
        import pika
        from pika.exceptions import AMQPError, UnroutableError

        body = json.dumps(payload, default=str, separators=(",", ":")).encode("utf-8")
        properties = pika.BasicProperties(
            content_type="application/json",
            content_encoding="utf-8",
            delivery_mode=2,
            message_id=str(uuid.uuid4()),
            timestamp=int(time.time()),
            app_id="numaq",
        )
        with self._producer_lock:
            for attempt in range(2):
                try:
                    channel = self._ensure_producer_locked()
                    channel.basic_publish(
                        exchange="",
                        routing_key=QUEUE_NAME,
                        body=body,
                        properties=properties,
                        mandatory=True,
                    )
                    return
                except (AMQPError, UnroutableError, OSError) as exc:
                    logger.warning("RabbitMQ publish attempt %s failed: %s", attempt + 1, exc)
                    self._close_producer_locked()
                    if attempt == 1:
                        raise BrokerUnavailableError("RabbitMQ publish failed") from exc
                    time.sleep(0.25)
                except Exception as exc:  # noqa: BLE001
                    self._close_producer_locked()
                    raise BrokerUnavailableError("RabbitMQ publish failed") from exc

    # -------------------------------------------------------------- local loop
    async def _local_consumer_loop(self) -> None:
        while True:
            try:
                payload = await self._local_queue.get()
            except asyncio.CancelledError:
                raise
            try:
                if self._handler is None:
                    raise RuntimeError("No payment handler registered")
                await self._handler(payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("Poison/failed payment isolated to DLQ: %s", exc)
                record = self._record_dlq(payload, str(exc), source="in-process")
                await self._emit_event(
                    {
                        "type": "dlq",
                        "data": record,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                )
            finally:
                self._local_queue.task_done()

    async def _emit_event(self, event: dict[str, Any]) -> None:
        if self._event_callback is None:
            return
        try:
            await self._event_callback(event)
        except Exception as exc:  # noqa: BLE001
            logger.warning("WebSocket event delivery failed: %s", exc)

    def _emit_event_threadsafe(self, event: dict[str, Any]) -> None:
        if self._event_callback is None or self._loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._emit_event(event), self._loop)
        except RuntimeError:
            pass

    # ------------------------------------------------------------- rabbit loop
    def _rabbit_consumer_loop(self) -> None:
        import pika

        while not self._stop_event.is_set():
            try:
                conn = pika.BlockingConnection(self._parameters())
                self._consumer_connection = conn
                channel = conn.channel()
                self._declare_topology(channel)
                channel.basic_qos(prefetch_count=self.prefetch)
                channel.basic_consume(
                    queue=QUEUE_NAME,
                    on_message_callback=self._on_rabbit_message,
                    auto_ack=False,
                )
                logger.info("RabbitMQ consumer consuming %s", QUEUE_NAME)
                channel.start_consuming()
            except Exception as exc:  # noqa: BLE001
                if not self._stop_event.is_set():
                    logger.warning("RabbitMQ consumer disconnected: %s", exc)
                    time.sleep(2)
            finally:
                self._consumer_connection = None
                try:
                    if "conn" in locals() and conn.is_open:
                        conn.close()
                except Exception:  # noqa: BLE001
                    pass

    def _on_rabbit_message(self, channel: Any, method: Any, properties: Any, body: bytes) -> None:
        payload: Any = None
        try:
            payload = json.loads(body.decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Queue payload must be a JSON object")
            if self._handler is None or self._loop is None:
                raise RuntimeError("Worker handler not ready")
            future = asyncio.run_coroutine_threadsafe(self._handler(payload), self._loop)
            future.result(timeout=120)
            channel.basic_ack(delivery_tag=method.delivery_tag)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Rejecting malformed/failed queue payload (%s)", exc)
            try:
                channel.basic_nack(delivery_tag=method.delivery_tag, requeue=False)
            except Exception as nack_exc:  # noqa: BLE001
                logger.error("Could not NACK delivery: %s", nack_exc)
            if isinstance(payload, dict):
                record = self._record_dlq(payload, str(exc), source="rabbitmq")
            else:
                record = self._record_dlq(
                    {"raw": body.decode("utf-8", errors="replace")},
                    str(exc),
                    source="rabbitmq",
                )
            self._emit_event_threadsafe(
                {
                    "type": "dlq",
                    "data": record,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )

    # --------------------------------------------------------------------- DLQ
    def _record_dlq(self, payload: Any, reason: str, source: str = "payments.incoming") -> dict[str, Any]:
        if isinstance(payload, dict):
            safe_payload = payload
        else:
            safe_payload = {"raw": str(payload)}
        record = {
            "id": f"dlq_{uuid.uuid4().hex[:16]}",
            "payload": safe_payload,
            "reason": str(reason)[:500],
            "source": source,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self._dlq_records.appendleft(record)
        return record

    def dlq_messages(self) -> list[dict[str, Any]]:
        return list(self._dlq_records)

    async def clear_dlq(self) -> int:
        records = len(self._dlq_records)
        purged = 0
        if self.backend == "rabbitmq":
            purged = await asyncio.to_thread(self._purge_rabbit_dlq)
        self._dlq_records.clear()
        return max(records, purged)

    def _purge_rabbit_dlq(self) -> int:
        import pika

        conn = pika.BlockingConnection(self._parameters())
        try:
            channel = conn.channel()
            self._declare_topology(channel)
            result = channel.queue_purge(queue=DLQ_NAME)
            return int(getattr(result.method, "message_count", 0) or 0)
        finally:
            conn.close()

    async def retry_dlq(self) -> tuple[int, int]:
        """Republish tracked DLQ payloads and clear the queue.

        Schema-valid records re-enter the normal pipeline. Poison records that
        remain malformed are isolated again by the worker, which is the correct
        production behaviour for non-retriable data.
        """
        records = list(self._dlq_records)
        retried = 0
        for record in records:
            try:
                await self.publish(record["payload"])
                retried += 1
            except Exception as exc:  # noqa: BLE001
                logger.warning("DLQ retry publish failed: %s", exc)
                break
        cleared = await self.clear_dlq()
        return retried, cleared

    # ------------------------------------------------------------------- stats
    async def get_stats(self) -> dict[str, Any]:
        if self.backend == "rabbitmq":
            try:
                stats = await asyncio.to_thread(self._rabbit_stats)
                self._last_stats = stats
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not read RabbitMQ stats: %s", exc)
                self._last_stats["stats_error"] = str(exc)
            return {
                "mode": self.mode,
                "queue_depth": int(self._last_stats.get("queue_depth", 0)),
                "dlq_count": int(self._last_stats.get("dlq_count", 0)),
                "dlq_tracked": len(self._dlq_records),
                "queue_name": QUEUE_NAME,
                "dlq_name": DLQ_NAME,
                "stats_error": self._last_stats.get("stats_error"),
            }
        return {
            "mode": self.mode,
            "queue_depth": self._local_queue.qsize(),
            "dlq_count": len(self._dlq_records),
            "dlq_tracked": len(self._dlq_records),
            "queue_name": QUEUE_NAME,
            "dlq_name": DLQ_NAME,
            "stats_error": None,
        }

    def _rabbit_stats(self) -> dict[str, Any]:
        import pika

        conn = pika.BlockingConnection(self._parameters())
        try:
            channel = conn.channel()
            incoming = channel.queue_declare(queue=QUEUE_NAME, passive=True)
            dlq = channel.queue_declare(queue=DLQ_NAME, passive=True)
            return {
                "queue_depth": int(incoming.method.message_count),
                "dlq_count": int(dlq.method.message_count),
                "stats_error": None,
            }
        finally:
            conn.close()

    @property
    def queue_depth(self) -> int:
        return self._local_queue.qsize() if self.backend != "rabbitmq" else int(
            self._last_stats.get("queue_depth", 0)
        )

    @property
    def dlq_count(self) -> int:
        return len(self._dlq_records)
