"""Idempotency + causal online feature state.

Primary adapter: Redis (atomic SET NX EX for idempotency and a per-VPA
distributed lock around feature state). Automatic fallback: a thread-safe,
TTL-aware in-process store.

The feature math below is a line-for-line mirror of
``ml.generate_and_train._build_causal_features``. State is updated strictly
after the current feature vector is produced, so no future information leaks.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger("numaq.cache")

ALPHA = 0.25
STATE_TTL_SECONDS = 7 * 24 * 3600
IST = timezone(timedelta(hours=5, minutes=30))


class CacheUnavailableError(RuntimeError):
    """Raised when a feature state cannot be locked/updated."""


def _empty_state() -> dict[str, Any]:
    return {
        "mean": 0.0,
        "var": 0.0,
        "n": 0,
        "last_ts": None,
        "last_city": None,
        "devices": [],
        "window": [],
    }


def _ist_hour(ts: float) -> float:
    dt = datetime.fromtimestamp(float(ts), tz=IST)
    return dt.hour + dt.minute / 60.0 + dt.second / 3600.0


def _near_limit(amount: float) -> float:
    return float((45_000.0 <= amount < 50_000.0) or (90_000.0 <= amount < 100_000.0))


def compute_features_and_update(
    state: dict[str, Any],
    amount: float,
    city_code: str,
    ts: float,
    device_id: str,
) -> tuple[dict[str, float], dict[str, Any]]:
    """Emit the current 13-feature vector, then advance state.

    This function is pure apart from mutating a copied state object and is used
    by both the online cache and the demo state primer.
    """
    state = {
        "mean": float(state.get("mean", 0.0)),
        "var": float(state.get("var", 0.0)),
        "n": int(state.get("n", 0)),
        "last_ts": state.get("last_ts"),
        "last_city": state.get("last_city"),
        "devices": list(state.get("devices", [])),
        "window": [list(item) for item in state.get("window", [])],
    }
    ts = float(ts)
    amount = float(amount)
    city = str(city_code).upper()
    device = str(device_id)

    window = [(float(t), float(a)) for t, a in state["window"] if float(t) >= ts - 3_600.0]
    count_15m = sum(1 for t, _ in window if t >= ts - 900.0)
    sum_1h = sum(a for _, a in window)

    mean = state["mean"]
    var = state["var"]
    n = state["n"]
    zscore = (amount - mean) / math.sqrt(var) if n > 0 and var > 1e-12 else 0.0
    ratio = amount / mean if mean > 0 else 1.0
    last_ts = state["last_ts"]
    seconds_since = (ts - float(last_ts)) if last_ts is not None else 86_400.0
    devices = set(state["devices"])
    is_new_device = 1.0 if device not in devices else 0.0
    last_city = state["last_city"]
    is_geo_jump = 1.0 if last_city is not None and city != last_city else 0.0
    hour = _ist_hour(ts)
    hour_sin = math.sin(2.0 * math.pi * hour / 24.0)
    hour_cos = math.cos(2.0 * math.pi * hour / 24.0)
    is_night = 1.0 if (hour < 6.0 or hour >= 22.0) else 0.0

    features = {
        "amount": amount,
        "log_amount": math.log1p(max(amount, 0.0)),
        "amount_zscore": float(zscore),
        "amount_ratio_user_mean": float(ratio),
        "tx_count_15m": float(count_15m),
        "tx_sum_1h": float(sum_1h),
        "seconds_since_last_tx": float(min(seconds_since, 86_400.0)),
        "is_new_device": float(is_new_device),
        "is_geo_jump": float(is_geo_jump),
        "hour_sin": float(hour_sin),
        "hour_cos": float(hour_cos),
        "is_night_window": float(is_night),
        "near_limit_flag": _near_limit(amount),
    }

    # Causal update AFTER feature emission.
    old_mean = mean
    new_mean = ALPHA * amount + (1.0 - ALPHA) * old_mean
    new_var = ALPHA * (amount - old_mean) ** 2 + (1.0 - ALPHA) * var
    devices.add(device)
    if len(devices) > 100:
        devices = set(sorted(devices)[-100:])
    window.append((ts, amount))
    window = [(t, a) for t, a in window if t >= ts - 3_600.0]
    new_state = {
        "mean": new_mean,
        "var": new_var,
        "n": n + 1,
        "last_ts": ts,
        "last_city": city,
        "devices": sorted(devices),
        "window": [[t, a] for t, a in window],
    }
    return features, new_state


class FeatureCache:
    def __init__(self, redis_url: str):
        self.redis_url = (redis_url or "").strip()
        self.mode = "local-fallback"
        self.backend = "memory"
        self._redis = None
        self._lock = threading.RLock()
        self._idempotency: dict[str, float] = {}
        self._states: dict[str, tuple[float, dict[str, Any]]] = {}
        self._claims_since_cleanup = 0
        self._closed = False

        if self.redis_url:
            try:
                import redis

                client = redis.Redis.from_url(
                    self.redis_url,
                    decode_responses=True,
                    socket_connect_timeout=2,
                    socket_timeout=3,
                    health_check_interval=30,
                )
                client.ping()
                self._redis = client
                self.mode = "cloud"
                self.backend = "redis"
                logger.info("FeatureCache connected to Redis")
            except Exception as exc:  # noqa: BLE001 - intentional fallback
                logger.warning("Redis unavailable (%s); using in-memory TTL store", exc)
                self._redis = None
                self.mode = "local-fallback"
                self.backend = "memory"

        logger.info("FeatureCache mode: %s", self.mode)

    # ---------------------------------------------------------- idempotency
    def claim_idempotency_key(self, key: str, ttl: int = 3600) -> bool:
        """Atomically claim an Idempotency-Key. Returns False on replay."""
        if not key:
            return False
        if self._redis is not None:
            try:
                return bool(self._redis.set(f"numaq:idem:{key}", "1", nx=True, ex=max(1, ttl)))
            except Exception as exc:  # noqa: BLE001
                logger.error("Redis idempotency claim failed: %s", exc)
                raise CacheUnavailableError("Idempotency store unavailable") from exc

        now = time.time()
        with self._lock:
            self._claims_since_cleanup += 1
            if self._claims_since_cleanup >= 512:
                self._claims_since_cleanup = 0
                expired = [k for k, exp in self._idempotency.items() if exp <= now]
                for k in expired:
                    self._idempotency.pop(k, None)
            expiry = self._idempotency.get(key)
            if expiry is not None and expiry > now:
                return False
            self._idempotency[key] = now + max(1, ttl)
            return True

    def release_idempotency_key(self, key: str) -> None:
        if not key:
            return
        if self._redis is not None:
            try:
                self._redis.delete(f"numaq:idem:{key}")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Could not release idempotency key %s: %s", key, exc)
            return
        with self._lock:
            self._idempotency.pop(key, None)

    # ------------------------------------------------------- online features
    def get_and_update_vpa_features(
        self,
        sender_vpa: str,
        amount: float,
        city_code: str,
        ts: float,
        device_id: str = "unregistered-device",
    ) -> dict[str, float]:
        """Compute causal features from prior state and atomically advance it."""
        ts = float(ts)
        amount = float(amount)
        city = str(city_code).upper()
        device = str(device_id)
        if self._redis is not None:
            return self._features_redis(sender_vpa, amount, city, ts, device)
        return self._features_memory(sender_vpa, amount, city, ts, device)

    def _features_redis(
        self, sender_vpa: str, amount: float, city: str, ts: float, device: str
    ) -> dict[str, float]:
        if self._redis is None:
            raise CacheUnavailableError("Redis is not initialized")
        lock = self._redis.lock(
            f"numaq:lock:vpa:{sender_vpa}", timeout=5, blocking_timeout=3
        )
        acquired = False
        try:
            acquired = bool(lock.acquire())
            if not acquired:
                raise CacheUnavailableError(f"Could not lock feature state for {sender_vpa}")
            key = f"numaq:vpa:{sender_vpa}"
            raw = self._redis.get(key)
            state = json.loads(raw) if raw else _empty_state()
            features, new_state = compute_features_and_update(state, amount, city, ts, device)
            self._redis.set(key, json.dumps(new_state, separators=(",", ":")), ex=STATE_TTL_SECONDS)
            return features
        except CacheUnavailableError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error("Redis feature update failed for %s: %s", sender_vpa, exc)
            raise CacheUnavailableError("Feature state store unavailable") from exc
        finally:
            if acquired:
                try:
                    lock.release()
                except Exception:  # noqa: BLE001
                    pass

    def _features_memory(
        self, sender_vpa: str, amount: float, city: str, ts: float, device: str
    ) -> dict[str, float]:
        now = time.time()
        with self._lock:
            cached = self._states.get(sender_vpa)
            if cached is not None and cached[0] > now:
                state = cached[1]
            else:
                state = _empty_state()
            features, new_state = compute_features_and_update(state, amount, city, ts, device)
            self._states[sender_vpa] = (now + STATE_TTL_SECONDS, new_state)
            return features

    def prime_vpa_history(
        self,
        sender_vpa: str,
        amounts: list[float],
        timestamps: list[float],
        city_code: str,
        device_id: str,
    ) -> dict[str, float]:
        """Seed deterministic demo history into the causal state.

        Used only by the simulation endpoints so an attack can be scored against
        a realistic pre-existing customer baseline. It never fabricates ledger
        rows or model labels.
        """
        pairs = sorted(zip(timestamps, amounts), key=lambda item: item[0])
        state = _empty_state()
        features: dict[str, float] = {}
        for ts, amount in pairs:
            features, state = compute_features_and_update(
                state, float(amount), city_code, float(ts), device_id
            )
        if self._redis is not None:
            lock = self._redis.lock(f"numaq:lock:vpa:{sender_vpa}", timeout=5, blocking_timeout=3)
            acquired = False
            try:
                acquired = bool(lock.acquire())
                if not acquired:
                    raise CacheUnavailableError(f"Could not lock feature state for {sender_vpa}")
                self._redis.set(
                    f"numaq:vpa:{sender_vpa}",
                    json.dumps(state, separators=(",", ":")),
                    ex=STATE_TTL_SECONDS,
                )
            finally:
                if acquired:
                    try:
                        lock.release()
                    except Exception:  # noqa: BLE001
                        pass
        else:
            with self._lock:
                self._states[sender_vpa] = (time.time() + STATE_TTL_SECONDS, state)
        return features

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._redis is not None:
            try:
                self._redis.close()
            except Exception:  # noqa: BLE001
                pass
