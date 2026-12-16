"""NumaQ - synthetic UPI corpus, causal feature engine and model training.

This module is intentionally deterministic (seed=42).  It generates a 100k-row
Indian UPI transaction corpus, builds a strictly causal online feature matrix,
performs a chronological train/calibration/test split, trains LightGBM, fits
Platt scaling, exports ONNX and writes the complete benchmark metadata consumed
by the FastAPI inference service.

Run from the repository root:

    python -m ml.generate_and_train
"""

from __future__ import annotations

import json
import math
import os
import platform
import sys
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    average_precision_score,
    brier_score_loss,
    precision_score,
    recall_score,
    roc_auc_score,
)

if hasattr(sys.stdout, "reconfigure"):
    # Windows terminals often default to cp1252; ensure ₹ and box-drawing output.
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
ARTIFACT_DIR = ROOT / "ml" / "artifacts"
ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)

SEED = 42
N_TRANSACTIONS = 100_000
N_USERS = 3_000
FRAUD_RATE = 0.014
N_FRAUD = int(round(N_TRANSACTIONS * FRAUD_RATE))
N_LEGIT = N_TRANSACTIONS - N_FRAUD
FRAUD_SPLIT = {"card_testing": 500, "ato": 500, "structuring": 400}
FEATURE_COLUMNS = [
    "amount",
    "log_amount",
    "amount_zscore",
    "amount_ratio_user_mean",
    "tx_count_15m",
    "tx_sum_1h",
    "seconds_since_last_tx",
    "is_new_device",
    "is_geo_jump",
    "hour_sin",
    "hour_cos",
    "is_night_window",
    "near_limit_flag",
]
IST = timezone(timedelta(hours=5, minutes=30))
START_TS = datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)
DAYS = 14
ALPHA = 0.25
FP_FRICTION_INR = 45.0
HOLD_PROB = 0.45
BLOCK_PROB = 0.80
BLOCK_EXPECTED_LOSS_INR = 20_000.0

CITIES = [
    "MUMBAI",
    "DELHI",
    "BENGALURU",
    "HYDERABAD",
    "PUNE",
    "CHENNAI",
    "KOLKATA",
    "AHMEDABAD",
    "JAIPUR",
    "LUCKNOW",
    "SURAT",
    "INDORE",
]
BANKS = ["okhdfcbank", "okicici", "oksbi", "okaxis", "ybl", "paytm", "apl"]
FIRST_NAMES = [
    "aarav", "ananya", "advait", "anika", "arjun", "bhavya", "chirag", "diya",
    "dhruv", "esha", "farhan", "gauri", "harsh", "isha", "jai", "kavya",
    "karan", "kiara", "laksh", "meera", "mihir", "naina", "neel", "nisha",
    "om", "pari", "pranav", "riya", "rohan", "saanvi", "sahil", "sara",
    "shiv", "tara", "tanmay", "trisha", "uday", "vani", "varun", "zoya",
    "aditya", "akanksha", "amit", "anjali", "ankit", "ayesha", "dev", "gauri",
    "harini", "imran", "jhanvi", "kabir", "khushi", "manav", "maya", "naveen",
    "palak", "rahul", "rhea", "sarthak", "shreya", "siddharth", "sneha", "tejas",
    "uma", "ved", "vidya", "yash", "zara", "abhinav", "aditi", "akash", "alisha",
    "ansh", "bhoomi", "chetan", "daksh", "drishti", "gagan", "het", "ishaan",
    "janvi", "krish", "lavanya", "mohit", "naman", "ojas", "priya", "ravi",
    "rudra", "samar", "tanvi", "utkarsh", "vaibhav", "yukti",
]
LAST_NAMES = [
    "sharma", "patel", "iyer", "reddy", "singh", "gupta", "nair", "mehta",
    "joshi", "verma", "rao", "das", "banerjee", "kulkarni", "menon", "chopra",
    "agarwal", "bose", "pillai", "saxena", "mishra", "kapoor", "malhotra",
    "khan", "desai", "shetty", "jain", "bhat", "chauhan", "srinivasan",
]
PERSONA_CONFIG = {
    "Student": {
        "count": 1_500,
        "median_amount": 420.0,
        "sigma": 0.72,
        "activity_weight": 1.00,
        "peaks": [(11, 1.5, 0.30), (19, 2.0, 0.38), (23, 1.0, 0.18)],
    },
    "Salaried": {
        "count": 1_050,
        "median_amount": 1_450.0,
        "sigma": 0.86,
        "activity_weight": 1.18,
        "peaks": [(9, 1.4, 0.22), (13, 1.2, 0.20), (20, 2.0, 0.40)],
    },
    "MSME Merchant": {
        "count": 450,
        "median_amount": 4_200.0,
        "sigma": 1.03,
        "activity_weight": 1.55,
        "peaks": [(11, 1.8, 0.28), (15, 1.6, 0.27), (19, 2.0, 0.34)],
    },
}


def _sigmoid(x: np.ndarray | float) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(x, -35.0, 35.0)))


def _logit(p: np.ndarray) -> np.ndarray:
    p = np.clip(np.asarray(p, dtype=np.float64), 1e-7, 1.0 - 1e-7)
    return np.log(p / (1.0 - p))


def _ist_hour(ts: float) -> float:
    dt = datetime.fromtimestamp(float(ts), tz=IST)
    return dt.hour + dt.minute / 60.0 + dt.second / 3600.0


def _near_limit(amount: float) -> int:
    return int((45_000.0 <= amount < 50_000.0) or (90_000.0 <= amount < 100_000.0))


def _hour_profile(persona: str) -> np.ndarray:
    hours = np.arange(24, dtype=np.float64)
    p = np.full(24, 0.004, dtype=np.float64)
    for center, width, weight in PERSONA_CONFIG[persona]["peaks"]:
        delta = np.minimum(np.abs(hours - center), 24.0 - np.abs(hours - center))
        p += weight * np.exp(-0.5 * (delta / width) ** 2)
    return p / p.sum()


def _build_profiles(rng: np.random.Generator) -> pd.DataFrame:
    personas: list[str] = []
    for persona, cfg in PERSONA_CONFIG.items():
        personas.extend([persona] * cfg["count"])
    rng.shuffle(personas)

    rows: list[dict[str, Any]] = []
    used_vpas: set[str] = set()
    for idx, persona in enumerate(personas):
        for _ in range(50):
            first = FIRST_NAMES[int(rng.integers(len(FIRST_NAMES)))]
            last = LAST_NAMES[int(rng.integers(len(LAST_NAMES)))]
            bank = BANKS[int(rng.integers(len(BANKS)))]
            vpa = f"{first}.{last}.{idx:04d}@{bank}"
            if vpa not in used_vpas:
                used_vpas.add(vpa)
                break
        else:  # deterministic uniqueness fallback
            vpa = f"user.{idx:04d}@upi"

        cfg = PERSONA_CONFIG[persona]
        median = float(cfg["median_amount"])
        # Persona-level variation keeps a realistic cohort spread.
        median *= float(np.exp(rng.normal(0.0, 0.34)))
        rows.append(
            {
                "user_id": f"usr_{idx:04d}",
                "vpa": vpa,
                "persona": persona,
                "home_city": CITIES[int(rng.integers(len(CITIES)))],
                "home_device": f"dev_{idx:04d}_{int(rng.integers(1_000_000)):06d}",
                "typical_amount": round(float(np.clip(median, 80.0, 8_000.0)), 2),
                "activity_weight": float(cfg["activity_weight"] * rng.gamma(2.1, 0.52)),
            }
        )
    return pd.DataFrame(rows)


def _generate_legit(profiles: pd.DataFrame, rng: np.random.Generator) -> pd.DataFrame:
    weights = profiles["activity_weight"].to_numpy(dtype=np.float64)
    probs = weights / weights.sum()
    counts = rng.multinomial(N_LEGIT, probs)
    hour_profiles = {p: _hour_profile(p) for p in PERSONA_CONFIG}
    rows: list[dict[str, Any]] = []
    tx_counter = 0

    for user_idx, profile in profiles.iterrows():
        n = int(counts[user_idx])
        if n == 0:
            continue
        persona = str(profile["persona"])
        typical = float(profile["typical_amount"])
        days = rng.integers(0, DAYS, size=n)
        hours = rng.choice(24, size=n, p=hour_profiles[persona])
        minutes = rng.integers(0, 60, size=n)
        seconds = rng.integers(0, 60, size=n)
        micros = rng.integers(0, 1_000_000, size=n)
        base = START_TS.timestamp()
        ts = (
            base
            + days.astype(np.float64) * 86_400.0
            + hours.astype(np.float64) * 3_600.0
            + minutes.astype(np.float64) * 60.0
            + seconds.astype(np.float64)
            + micros.astype(np.float64) / 1_000_000.0
        )

        amounts = rng.lognormal(
            mean=math.log(max(typical, 1.0)),
            sigma=float(PERSONA_CONFIG[persona]["sigma"]),
            size=n,
        )
        amounts = np.clip(np.round(amounts), 10.0, 100_000.0)
        # Deliberate legitimate overlap with attack archetypes.
        high_mask = rng.random(n) < 0.011
        amounts[high_mask] = np.round(
            rng.uniform(20_000.0, 95_000.0, size=int(high_mask.sum())), 2
        )
        near_mask = rng.random(n) < 0.011
        near_count = int(near_mask.sum())
        if near_count:
            limit = np.where(rng.random(near_count) < 0.5, 50_000.0, 100_000.0)
            amounts[near_mask] = np.round(limit - rng.uniform(40.0, 900.0, near_count), 2)
        micro_mask = rng.random(n) < 0.08
        amounts[micro_mask] = np.round(rng.uniform(10.0, 350.0, int(micro_mask.sum())), 2)

        new_device_mask = rng.random(n) < 0.075
        city_jump_mask = rng.random(n) < 0.050
        # Deliberate legitimate travel / new-device high-value behaviour.  The
        # resulting overlap with ATO is what keeps PR-AUC honest.
        legit_ato_mask = rng.random(n) < 0.008
        if legit_ato_mask.any():
            amounts[legit_ato_mask] = np.clip(
                np.round(typical * rng.uniform(3.0, 8.0, size=int(legit_ato_mask.sum()))),
                10.0,
                100_000.0,
            )
            new_device_mask[legit_ato_mask] = True
            city_jump_mask[legit_ato_mask] = True

        receiver_indices = rng.integers(0, N_USERS, size=n)
        receiver_indices = np.where(
            receiver_indices == user_idx, (receiver_indices + 1) % N_USERS, receiver_indices
        )

        # 12% of users get a rapid legitimate multi-payment cluster (family
        # transfers, micro-merchant settlement, subscription renewals).  Many
        # use a new device too, creating genuine overlap with card testing.
        burst = rng.random() < 0.12 and n >= 5
        if burst:
            burst_start = float(ts[int(rng.integers(n))])
            burst_indices = rng.choice(n, size=5, replace=False)
            for j in burst_indices:
                ts[int(j)] = burst_start + float(rng.uniform(0, 600))
                amounts[int(j)] = np.round(rng.uniform(10.0, 500.0), 2)
            if rng.random() < 0.40:
                new_device_mask[burst_indices] = True

        order = np.argsort(ts)
        for j in order:
            i = int(j)
            tx_counter += 1
            city = str(profile["home_city"])
            if city_jump_mask[i]:
                city = CITIES[int(rng.integers(len(CITIES)))]
            device = str(profile["home_device"])
            if new_device_mask[i]:
                device = f"dev_new_{tx_counter:07d}_{int(rng.integers(1_000_000)):06d}"
            rows.append(
                {
                    "tx_id": f"NQ{tx_counter:09d}",
                    "timestamp": float(ts[i]),
                    "sender_vpa": str(profile["vpa"]),
                    "receiver_vpa": str(profiles.iloc[int(receiver_indices[i])]["vpa"]),
                    "amount_inr": float(amounts[i]),
                    "city_code": city,
                    "device_id": device,
                    "persona": persona,
                    "is_fraud": 0,
                    "fraud_type": "legit",
                }
            )

    return pd.DataFrame(rows)


def _generate_fraud(profiles: pd.DataFrame, rng: np.random.Generator) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    base_ts = START_TS.timestamp()
    max_ts = base_ts + DAYS * 86_400.0 - 120.0
    fraud_counter = 0

    def random_receiver(user_idx: int) -> str:
        ridx = int(rng.integers(N_USERS))
        if ridx == user_idx:
            ridx = (ridx + 1) % N_USERS
        return str(profiles.iloc[ridx]["vpa"])

    # Archetype 1: card / VPA testing bursts (50 bursts x 10 txns).
    for _ in range(FRAUD_SPLIT["card_testing"] // 10):
        user_idx = int(rng.integers(N_USERS))
        profile = profiles.iloc[user_idx]
        start = float(rng.uniform(base_ts, max_ts - 3_600.0))
        interval = 15.0
        for _ in range(10):
            interval = float(rng.uniform(15.0, 95.0))
            start += interval
            fraud_counter += 1
            rows.append(
                {
                    "tx_id": f"FR{ fraud_counter:09d}",
                    "timestamp": start,
                    "sender_vpa": str(profile["vpa"]),
                    "receiver_vpa": random_receiver(user_idx),
                    "amount_inr": round(float(rng.uniform(12.0, 180.0)), 2),
                    "city_code": str(profile["home_city"]),
                    "device_id": f"dev_bot_{fraud_counter:07d}_{int(rng.integers(1_000_000)):06d}",
                    "persona": str(profile["persona"]),
                    "is_fraud": 1,
                    "fraud_type": "card_testing",
                }
            )

    # Archetype 2: account takeover, 65% nocturnal, 3.5x-11x spend spike.
    for _ in range(FRAUD_SPLIT["ato"]):
        user_idx = int(rng.integers(N_USERS))
        profile = profiles.iloc[user_idx]
        typical = float(profile["typical_amount"])
        if rng.random() < 0.65:
            hour = int(rng.choice([22, 23, 0, 1, 2, 3, 4, 5]))
        else:
            hour = int(rng.integers(8, 21))
        day = int(rng.integers(0, DAYS))
        ts = (
            base_ts
            + day * 86_400.0
            + hour * 3_600.0
            + float(rng.uniform(0, 3_600))
        )
        amount = float(np.clip(round(typical * rng.uniform(3.5, 11.0), 2), 500.0, 100_000.0))
        city = str(profile["home_city"])
        while city == str(profile["home_city"]):
            city = CITIES[int(rng.integers(len(CITIES)))]
        fraud_counter += 1
        rows.append(
            {
                "tx_id": f"FR{fraud_counter:09d}",
                "timestamp": float(min(ts, max_ts)),
                "sender_vpa": str(profile["vpa"]),
                "receiver_vpa": random_receiver(user_idx),
                "amount_inr": amount,
                "city_code": city,
                "device_id": f"dev_ato_{fraud_counter:07d}_{int(rng.integers(1_000_000)):06d}",
                "persona": str(profile["persona"]),
                "is_fraud": 1,
                "fraud_type": "ato",
            }
        )

    # Archetype 3: structuring just below ₹50k / ₹1L thresholds.
    for _ in range(FRAUD_SPLIT["structuring"] // 5):
        user_idx = int(rng.integers(N_USERS))
        profile = profiles.iloc[user_idx]
        limit = 50_000.0 if rng.random() < 0.55 else 100_000.0
        start = float(rng.uniform(base_ts, max_ts - 6 * 3_600.0))
        for _ in range(5):
            start += float(rng.uniform(600.0, 6 * 3_600.0))
            fraud_counter += 1
            rows.append(
                {
                    "tx_id": f"FR{fraud_counter:09d}",
                    "timestamp": float(min(start, max_ts)),
                    "sender_vpa": str(profile["vpa"]),
                    "receiver_vpa": random_receiver(user_idx),
                    "amount_inr": round(limit - float(rng.uniform(60.0, 850.0)), 2),
                    "city_code": str(profile["home_city"]),
                    "device_id": str(profile["home_device"]),
                    "persona": str(profile["persona"]),
                    "is_fraud": 1,
                    "fraud_type": "structuring",
                }
            )

    return pd.DataFrame(rows)


def _build_causal_features(df: pd.DataFrame) -> pd.DataFrame:
    """Compute exactly the same online features used by backend.cache.

    State is advanced only after the current row's feature vector is emitted.
    The dataframe must already be sorted by (sender_vpa, timestamp).
    """
    out: dict[str, list[float]] = {name: [] for name in FEATURE_COLUMNS}
    df = df.sort_values(["sender_vpa", "timestamp", "tx_id"], kind="mergesort").reset_index(drop=True)

    for _, group in df.groupby("sender_vpa", sort=False):
        mean = 0.0
        var = 0.0
        n = 0
        last_ts: float | None = None
        last_city: str | None = None
        devices: set[str] = set()
        window: deque[tuple[float, float]] = deque()

        for row in group.itertuples(index=False):
            ts = float(row.timestamp)
            amount = float(row.amount_inr)
            city = str(row.city_code)
            device = str(row.device_id)

            while window and window[0][0] < ts - 3_600.0:
                window.popleft()
            count_15m = sum(1 for t, _ in window if t >= ts - 900.0)
            sum_1h = sum(a for _, a in window)

            if n > 0 and var > 1e-12:
                zscore = (amount - mean) / math.sqrt(var)
            else:
                zscore = 0.0
            ratio = amount / mean if mean > 0 else 1.0
            seconds_since = (ts - last_ts) if last_ts is not None else 86_400.0
            is_new_device = int(device not in devices)
            is_geo_jump = int(last_city is not None and city != last_city)
            hour = _ist_hour(ts)
            hour_sin = math.sin(2.0 * math.pi * hour / 24.0)
            hour_cos = math.cos(2.0 * math.pi * hour / 24.0)
            is_night = int(hour < 6.0 or hour >= 22.0)

            out["amount"].append(amount)
            out["log_amount"].append(math.log1p(max(amount, 0.0)))
            out["amount_zscore"].append(float(zscore))
            out["amount_ratio_user_mean"].append(float(ratio))
            out["tx_count_15m"].append(float(count_15m))
            out["tx_sum_1h"].append(float(sum_1h))
            out["seconds_since_last_tx"].append(float(min(seconds_since, 86_400.0)))
            out["is_new_device"].append(float(is_new_device))
            out["is_geo_jump"].append(float(is_geo_jump))
            out["hour_sin"].append(float(hour_sin))
            out["hour_cos"].append(float(hour_cos))
            out["is_night_window"].append(float(is_night))
            out["near_limit_flag"].append(float(_near_limit(amount)))

            # Strictly causal update AFTER feature emission.
            old_mean = mean
            mean = ALPHA * amount + (1.0 - ALPHA) * old_mean
            var = ALPHA * (amount - old_mean) ** 2 + (1.0 - ALPHA) * var
            n += 1
            window.append((ts, amount))
            devices.add(device)
            if len(devices) > 100:
                # Bounded memory: retain a deterministic recent subset.
                devices = set(sorted(devices)[-100:])
            last_ts = ts
            last_city = city

    feature_df = pd.DataFrame(out)
    return pd.concat([df.reset_index(drop=True), feature_df], axis=1)


def _benford_kl(amounts: np.ndarray) -> float:
    amounts = np.asarray(amounts, dtype=np.float64)
    amounts = amounts[np.isfinite(amounts) & (amounts >= 1.0)]
    if amounts.size == 0:
        return 0.0
    first = np.array([int(str(int(abs(a)))[0]) for a in amounts], dtype=np.int64)
    first = first[(first >= 1) & (first <= 9)]
    observed = np.bincount(first, minlength=10)[1:10].astype(np.float64)
    observed /= max(observed.sum(), 1.0)
    expected = np.log10(1.0 + 1.0 / np.arange(1, 10, dtype=np.float64))
    mask = observed > 0
    return float(np.sum(observed[mask] * np.log(observed[mask] / expected[mask])))


def _evaluate(
    y_true: np.ndarray,
    raw: np.ndarray,
    calibrated: np.ndarray,
    amounts: np.ndarray,
    hold_prob: float,
    block_prob: float,
    block_el: float,
    friction: float,
) -> dict[str, Any]:
    decisions = np.where(
        (calibrated >= block_prob) | (calibrated * amounts >= block_el),
        "BLOCKED",
        np.where(calibrated >= hold_prob, "HELD", "SETTLED"),
    )
    flagged = decisions != "SETTLED"
    fraud_flagged = flagged & (y_true == 1)
    legit_flagged = flagged & (y_true == 0)
    fp_count = int(legit_flagged.sum())
    fraud_count = int((y_true == 1).sum())
    legit_count = int((y_true == 0).sum())
    return {
        "pr_auc": float(average_precision_score(y_true, calibrated)),
        "roc_auc": float(roc_auc_score(y_true, calibrated)),
        "brier_raw": float(brier_score_loss(y_true, raw)),
        "brier_calibrated": float(brier_score_loss(y_true, calibrated)),
        "policy_recall": float(recall_score(y_true, flagged, zero_division=0)),
        "policy_precision": float(precision_score(y_true, flagged, zero_division=0)),
        "false_positive_rate": float(fp_count / max(legit_count, 1)),
        "false_positive_count": fp_count,
        "fp_friction_inr": float(fp_count * friction),
        "fraud_prevented_inr": float(np.sum(amounts[fraud_flagged])),
        "fraud_prevented_expected_inr": float(
            np.sum(amounts[fraud_flagged] * calibrated[fraud_flagged])
        ),
        "flagged_count": int(flagged.sum()),
        "fraud_count": fraud_count,
        "legit_count": legit_count,
        "held_count": int((decisions == "HELD").sum()),
        "blocked_count": int((decisions == "BLOCKED").sum()),
        "settled_count": int((decisions == "SETTLED").sum()),
        "benford_kl": _benford_kl(amounts),
    }


def _convert_onnx(model: lgb.LGBMClassifier, n_features: int) -> tuple[Any, str, int, str]:
    from onnxmltools.convert.common.data_types import FloatTensorType
    import onnxmltools
    import onnx
    import onnxruntime as ort

    initial_types = [("float_input", FloatTensorType([None, n_features]))]
    onnx_model = onnxmltools.convert_lightgbm(
        model,
        initial_types=initial_types,
        target_opset=15,
        zipmap=False,
    )
    # These helpers mutate in-place and return None.
    onnxmltools.utils.set_model_domain(onnx_model, "ai.numaq")
    onnxmltools.utils.set_model_version(onnx_model, 1)
    onnx_path = ARTIFACT_DIR / "fraud_model.onnx"
    onnx.save_model(onnx_model, str(onnx_path))

    sess = ort.InferenceSession(
        str(onnx_path),
        sess_options=_ort_options(),
        providers=["CPUExecutionProvider"],
    )
    input_name = sess.get_inputs()[0].name
    probe = sess.run(None, {input_name: np.zeros((1, n_features), dtype=np.float32)})
    output_index = 0
    for idx, output in enumerate(probe):
        arr = np.asarray(output)
        if arr.ndim == 2 and arr.shape[1] == 2:
            output_index = idx
            break
    return sess, input_name, output_index, str(onnx_path)


def _ort_options():
    import onnxruntime as ort

    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return opts


def _onnx_probability(sess, input_name: str, row: np.ndarray) -> float:
    outputs = sess.run(None, {input_name: row.astype(np.float32)})
    for output in outputs:
        arr = np.asarray(output)
        if arr.ndim == 2 and arr.shape[1] == 2:
            return float(arr[0, 1])
    arr = np.asarray(outputs[0])
    if arr.ndim == 2 and arr.shape[1] == 1:
        return float(arr[0, 0])
    return float(np.asarray(arr).reshape(-1)[-1])


def _benchmark(
    model: lgb.LGBMClassifier,
    sess,
    input_name: str,
    X: np.ndarray,
    rng: np.random.Generator,
    n: int = 500,
) -> dict[str, float]:
    idx = rng.integers(0, len(X), size=n)
    for i in idx[:30]:
        model.predict_proba(X[i : i + 1])
        _onnx_probability(sess, input_name, X[i : i + 1])

    lgb_times: list[float] = []
    onnx_times: list[float] = []
    for i in idx:
        row = X[i : i + 1]
        t0 = time.perf_counter_ns()
        model.predict_proba(row)
        lgb_times.append((time.perf_counter_ns() - t0) / 1_000_000.0)

        t0 = time.perf_counter_ns()
        _onnx_probability(sess, input_name, row)
        onnx_times.append((time.perf_counter_ns() - t0) / 1_000_000.0)

    lgb_arr = np.asarray(lgb_times)
    onnx_arr = np.asarray(onnx_times)
    return {
        "n_inferences": n,
        "lightgbm_p50_ms": float(np.percentile(lgb_arr, 50)),
        "lightgbm_p95_ms": float(np.percentile(lgb_arr, 95)),
        "onnx_p50_ms": float(np.percentile(onnx_arr, 50)),
        "onnx_p95_ms": float(np.percentile(onnx_arr, 95)),
        "speedup_p95": float(np.percentile(lgb_arr, 95) / max(np.percentile(onnx_arr, 95), 1e-9)),
    }


def main() -> None:
    print("=" * 78)
    print("NumaQ :: synthetic UPI corpus + causal ML training")
    print("=" * 78)
    rng = np.random.default_rng(SEED)
    np.random.seed(SEED)

    print("[1/8] Building 3,000 VPA personas ...")
    profiles = _build_profiles(rng)
    print(
        f"      personas: {profiles['persona'].value_counts().to_dict()} | "
        f"unique VPAs: {profiles['vpa'].nunique()}"
    )

    print("[2/8] Generating legitimate UPI traffic and injecting 1.4% fraud ...")
    legit = _generate_legit(profiles, rng)
    fraud = _generate_fraud(profiles, rng)
    df = pd.concat([legit, fraud], ignore_index=True)
    df = df.drop_duplicates(subset=["tx_id"]).reset_index(drop=True)
    # The generator is exact; assert rather than silently shipping a different corpus.
    if len(df) != N_TRANSACTIONS:
        raise RuntimeError(f"Expected {N_TRANSACTIONS} rows, generated {len(df)}")
    if int(df["is_fraud"].sum()) != N_FRAUD:
        raise RuntimeError("Fraud count mismatch")

    print(
        f"      rows={len(df):,} | fraud={int(df['is_fraud'].sum()):,} "
        f"({df['is_fraud'].mean():.3%}) | VPAs={df['sender_vpa'].nunique():,}"
    )

    print("[3/8] Computing 13 strictly causal online features ...")
    featured = _build_causal_features(df)
    featured = featured.sort_values(["timestamp", "tx_id"], kind="mergesort").reset_index(drop=True)

    n_train = int(len(featured) * 0.70)
    n_cal = int(len(featured) * 0.15)
    train_df = featured.iloc[:n_train].copy()
    cal_df = featured.iloc[n_train : n_train + n_cal].copy()
    test_df = featured.iloc[n_train + n_cal :].copy()
    X_train = train_df[FEATURE_COLUMNS].to_numpy(dtype=np.float64)
    y_train = train_df["is_fraud"].to_numpy(dtype=np.int64)
    X_cal = cal_df[FEATURE_COLUMNS].to_numpy(dtype=np.float64)
    y_cal = cal_df["is_fraud"].to_numpy(dtype=np.int64)
    X_test = test_df[FEATURE_COLUMNS].to_numpy(dtype=np.float64)
    y_test = test_df["is_fraud"].to_numpy(dtype=np.int64)
    amounts_test = test_df["amount_inr"].to_numpy(dtype=np.float64)
    print(
        f"      train={len(train_df):,} ({train_df['timestamp'].min():.0f}-{train_df['timestamp'].max():.0f}) | "
        f"cal={len(cal_df):,} | test={len(test_df):,} | "
        f"test fraud={int(y_test.sum())}"
    )

    print("[4/8] Training LightGBM classifier ...")
    model = lgb.LGBMClassifier(
        objective="binary",
        n_estimators=420,
        learning_rate=0.045,
        num_leaves=31,
        max_depth=-1,
        min_child_samples=36,
        subsample=0.90,
        colsample_bytree=0.90,
        reg_alpha=0.10,
        reg_lambda=1.20,
        n_jobs=-1,
        random_state=SEED,
        verbosity=-1,
    )
    model.fit(X_train, y_train)
    raw_cal = model.predict_proba(X_cal)[:, 1]
    raw_test = model.predict_proba(X_test)[:, 1]

    print("[5/8] Fitting Platt calibration on chronological 15% window ...")
    cal_logits = _logit(raw_cal).reshape(-1, 1)
    platt = LogisticRegression(C=1e6, solver="newton-cg", max_iter=2_000, random_state=SEED)
    platt.fit(cal_logits, y_cal)
    coef = float(platt.coef_[0, 0])
    intercept = float(platt.intercept_[0])
    calibrated_cal = _sigmoid(coef * _logit(raw_cal) + intercept)
    calibrated_test = _sigmoid(coef * _logit(raw_test) + intercept)

    metrics = _evaluate(
        y_test,
        raw_test,
        calibrated_test,
        amounts_test,
        HOLD_PROB,
        BLOCK_PROB,
        BLOCK_EXPECTED_LOSS_INR,
        FP_FRICTION_INR,
    )
    cal_metrics = _evaluate(
        y_cal,
        raw_cal,
        calibrated_cal,
        cal_df["amount_inr"].to_numpy(dtype=np.float64),
        HOLD_PROB,
        BLOCK_PROB,
        BLOCK_EXPECTED_LOSS_INR,
        FP_FRICTION_INR,
    )
    if not (0.70 <= metrics["pr_auc"] <= 0.95):
        print(
            f"WARNING: PR-AUC {metrics['pr_auc']:.4f} is outside the realistic "
            "target band [0.70, 0.95]."
        )

    print(
        f"      PR-AUC={metrics['pr_auc']:.4f} ROC-AUC={metrics['roc_auc']:.4f} "
        f"Brier raw={metrics['brier_raw']:.5f} calibrated={metrics['brier_calibrated']:.5f}"
    )
    print(
        f"      policy recall={metrics['policy_recall']:.3f} "
        f"FPR={metrics['false_positive_rate']:.4f} "
        f"prevented=₹{metrics['fraud_prevented_inr']:,.0f} "
        f"Benford KL={metrics['benford_kl']:.5f}"
    )

    print("[6/8] Exporting LightGBM joblib + ONNX ...")
    joblib.dump(model, ARTIFACT_DIR / "lgbm_model.joblib", compress=3)
    sess, input_name, output_index, onnx_path = _convert_onnx(model, len(FEATURE_COLUMNS))
    probe_idx = np.arange(min(100, len(X_test)))
    onnx_raw = np.array(
        [_onnx_probability(sess, input_name, X_test[i : i + 1]) for i in probe_idx]
    )
    lgb_probe = model.predict_proba(X_test[probe_idx])[:, 1]
    max_delta = float(np.max(np.abs(onnx_raw - lgb_probe)))
    if max_delta > 1e-4:
        raise RuntimeError(f"ONNX conversion mismatch: max delta {max_delta}")
    print(f"      ONNX parity max delta={max_delta:.2e} | input={input_name}")

    print("[7/8] Benchmarking 500 single-row inferences ...")
    benchmark = _benchmark(model, sess, input_name, X_test, rng, n=500)
    print(
        f"      LightGBM p95={benchmark['lightgbm_p95_ms']:.3f}ms | "
        f"ONNX p50={benchmark['onnx_p50_ms']:.3f}ms p95={benchmark['onnx_p95_ms']:.3f}ms | "
        f"speedup={benchmark['speedup_p95']:.1f}x"
    )
    if benchmark["onnx_p95_ms"] >= 2.0:
        print("WARNING: ONNX p95 is above the 2ms target on this machine.")

    print("[8/8] Writing model metadata ...")
    demo_profiles = []
    for persona in PERSONA_CONFIG:
        subset = profiles[profiles["persona"] == persona].head(8)
        for row in subset.itertuples(index=False):
            demo_profiles.append(
                {
                    "vpa": str(row.vpa),
                    "persona": str(row.persona),
                    "home_city": str(row.home_city),
                    "home_device": str(row.home_device),
                    "typical_amount": float(row.typical_amount),
                }
            )

    feature_importance = {
        name: float(value)
        for name, value in sorted(
            zip(FEATURE_COLUMNS, model.feature_importances_), key=lambda x: x[1], reverse=True
        )
    }
    metadata = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "seed": SEED,
        "python": platform.python_version(),
        "dataset": {
            "rows": int(len(featured)),
            "users": int(profiles["vpa"].nunique()),
            "fraud_rows": int(featured["is_fraud"].sum()),
            "fraud_rate": float(featured["is_fraud"].mean()),
            "personas": {
                str(k): int(v) for k, v in profiles["persona"].value_counts().items()
            },
            "fraud_archetypes": {
                str(k): int(v) for k, v in fraud["fraud_type"].value_counts().items()
            },
            "start_ist": (START_TS + timedelta(hours=5, minutes=30)).isoformat(),
            "days": DAYS,
        },
        "feature_columns": FEATURE_COLUMNS,
        "feature_importance": feature_importance,
        "split": {
            "strategy": "chronological 70/15/15 after global timestamp sort",
            "train_rows": int(len(train_df)),
            "calibration_rows": int(len(cal_df)),
            "test_rows": int(len(test_df)),
            "train_fraud": int(y_train.sum()),
            "calibration_fraud": int(y_cal.sum()),
            "test_fraud": int(y_test.sum()),
            "train_end": datetime.fromtimestamp(
                float(train_df["timestamp"].max()), tz=timezone.utc
            ).isoformat(),
            "calibration_end": datetime.fromtimestamp(
                float(cal_df["timestamp"].max()), tz=timezone.utc
            ).isoformat(),
            "test_end": datetime.fromtimestamp(
                float(test_df["timestamp"].max()), tz=timezone.utc
            ).isoformat(),
        },
        "training": {
            "algorithm": "LightGBM LGBMClassifier",
            "n_estimators": 420,
            "learning_rate": 0.045,
            "num_leaves": 31,
            "min_child_samples": 36,
            "subsample": 0.90,
            "colsample_bytree": 0.90,
        },
        "calibration": {
            "method": "Platt scaling (LogisticRegression on logit raw probability)",
            "coef": coef,
            "intercept": intercept,
        },
        "policy": {
            "hold_prob": HOLD_PROB,
            "block_prob": BLOCK_PROB,
            "block_expected_loss_inr": BLOCK_EXPECTED_LOSS_INR,
            "fp_friction_inr": FP_FRICTION_INR,
        },
        "metrics": metrics,
        "calibration_metrics": cal_metrics,
        "dataset_benford_kl": _benford_kl(featured["amount_inr"].to_numpy(dtype=np.float64)),
        "benchmark": benchmark,
        "onnx": {
            "path": "ml/artifacts/fraud_model.onnx",
            "input_name": input_name,
            "output_index": output_index,
            "opset": 15,
            "provider": "CPUExecutionProvider",
            "parity_max_delta": max_delta,
        },
        "artifacts": {
            "onnx": "ml/artifacts/fraud_model.onnx",
            "lightgbm": "ml/artifacts/lgbm_model.joblib",
            "metadata": "ml/artifacts/model_meta.json",
        },
        "demo_profiles": demo_profiles,
        "sample_vpas": profiles["vpa"].head(40).tolist(),
    }
    meta_path = ARTIFACT_DIR / "model_meta.json"
    meta_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    print("\n" + "-" * 78)
    print(f"{'Offline benchmark (500 single-row calls)':<50}{'value':>24}")
    print("-" * 78)
    print(f"{'PR-AUC (test)':<50}{metrics['pr_auc']:>24.4f}")
    print(f"{'ROC-AUC (test)':<50}{metrics['roc_auc']:>24.4f}")
    print(f"{'Brier score raw / calibrated':<50}{metrics['brier_raw']:>11.5f} / {metrics['brier_calibrated']:.5f}")
    print(f"{'Expected-Loss policy recall':<50}{metrics['policy_recall']:>23.2%}")
    print(f"{'False-positive rate':<50}{metrics['false_positive_rate']:>23.2%}")
    print(f"{'Fraud prevented (test INR)':<50}{metrics['fraud_prevented_inr']:>24,.0f}")
    print(f"{'Benford KL divergence':<50}{metrics['benford_kl']:>24.5f}")
    print(f"{'LightGBM p95 (ms)':<50}{benchmark['lightgbm_p95_ms']:>24.3f}")
    print(f"{'ONNX p50 / p95 (ms)':<50}{benchmark['onnx_p50_ms']:>11.3f} / {benchmark['onnx_p95_ms']:.3f}")
    print(f"{'ONNX p95 speedup':<50}{benchmark['speedup_p95']:>23.2f}x")
    print("-" * 78)
    print(f"Artifacts: {ARTIFACT_DIR}")
    print("Training complete.")


if __name__ == "__main__":
    main()
