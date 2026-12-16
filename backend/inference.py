"""Low-latency ONNX fraud scoring, Platt calibration and lazy SHAP attribution."""

from __future__ import annotations

import json
import logging
import math
import threading
from pathlib import Path
from typing import Any

import numpy as np
import onnxruntime as ort

logger = logging.getLogger("numaq.inference")

FEATURE_LABELS = {
    "amount": "Transaction amount",
    "log_amount": "Log transaction amount",
    "amount_zscore": "Deviation from customer spend baseline",
    "amount_ratio_user_mean": "Amount multiple of customer mean",
    "tx_count_15m": "15-minute transaction velocity",
    "tx_sum_1h": "1-hour cumulative outflow",
    "seconds_since_last_tx": "Time since previous transaction",
    "is_new_device": "Unrecognised device",
    "is_geo_jump": "Geographic velocity jump",
    "hour_sin": "Diurnal time signal (sin)",
    "hour_cos": "Diurnal time signal (cos)",
    "is_night_window": "Night-window activity",
    "near_limit_flag": "Near regulatory reporting threshold",
}

DEFAULT_POLICY = {
    "hold_prob": 0.45,
    "block_prob": 0.80,
    "block_expected_loss_inr": 20_000.0,
    "fp_friction_inr": 45.0,
}


class ModelUnavailableError(RuntimeError):
    """Raised when the ONNX model artifacts are missing or invalid."""


def _sigmoid(value: float) -> float:
    value = max(-35.0, min(35.0, float(value)))
    return 1.0 / (1.0 + math.exp(-value))


class FraudInference:
    """Thread-safe inference facade loaded once per process."""

    def __init__(self, model_dir: str | Path, policy_overrides: dict[str, float] | None = None):
        self.model_dir = Path(model_dir)
        self.meta: dict[str, Any] = {}
        self.feature_columns: list[str] = []
        self.model_loaded = False
        self._session: ort.InferenceSession | None = None
        self._input_name = "float_input"
        self._output_index = 0
        self._platt_coef = 1.0
        self._platt_intercept = 0.0
        self._policy_lock = threading.RLock()
        self._shap_lock = threading.RLock()
        self._lgbm_model: Any = None
        self._explainer: Any = None
        self._explainer_kind = "uninitialized"
        self._explainer_disabled = False
        self.policy = dict(DEFAULT_POLICY)

        try:
            self._load(policy_overrides or {})
        except Exception as exc:  # noqa: BLE001 - health endpoint must stay alive
            self.model_loaded = False
            logger.exception("Fraud model could not be loaded: %s", exc)

    def _load(self, overrides: dict[str, float]) -> None:
        meta_path = self.model_dir / "model_meta.json"
        onnx_path = self.model_dir / "fraud_model.onnx"
        if not meta_path.exists() or not onnx_path.exists():
            raise ModelUnavailableError(
                "Model artifacts missing. Run: python -m ml.generate_and_train"
            )
        self.meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.feature_columns = list(self.meta.get("feature_columns") or [])
        if len(self.feature_columns) != 13:
            raise ModelUnavailableError("model_meta.json must contain 13 feature columns")

        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        self._session = ort.InferenceSession(
            str(onnx_path),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self._input_name = self._session.get_inputs()[0].name
        probe = np.zeros((1, len(self.feature_columns)), dtype=np.float32)
        outputs = self._session.run(None, {self._input_name: probe})
        self._output_index = self._select_output(outputs)

        calibration = self.meta.get("calibration", {})
        self._platt_coef = float(calibration.get("coef", 1.0))
        self._platt_intercept = float(calibration.get("intercept", 0.0))
        policy = self.meta.get("policy", {})
        self.policy = {
            "hold_prob": float(policy.get("hold_prob", DEFAULT_POLICY["hold_prob"])),
            "block_prob": float(policy.get("block_prob", DEFAULT_POLICY["block_prob"])),
            "block_expected_loss_inr": float(
                policy.get(
                    "block_expected_loss_inr", DEFAULT_POLICY["block_expected_loss_inr"]
                )
            ),
            "fp_friction_inr": float(
                policy.get("fp_friction_inr", DEFAULT_POLICY["fp_friction_inr"])
            ),
        }
        for key, value in overrides.items():
            if value is not None:
                self.policy[key] = float(value)
        self._validate_policy(self.policy)
        self.model_loaded = True
        logger.info(
            "ONNX model loaded | features=%s | PR-AUC=%.4f | calibration=(%.4f, %.4f)",
            len(self.feature_columns),
            float(self.meta.get("metrics", {}).get("pr_auc", 0.0)),
            self._platt_coef,
            self._platt_intercept,
        )

    @staticmethod
    def _select_output(outputs: list[np.ndarray]) -> int:
        for idx, output in enumerate(outputs):
            arr = np.asarray(output)
            if arr.ndim == 2 and arr.shape[1] == 2:
                return idx
        for idx, output in enumerate(outputs):
            arr = np.asarray(output)
            if arr.dtype.kind in "fc" and arr.size > 0 and "label" not in str(output.dtype):
                return idx
        return 0

    @staticmethod
    def _raw_probability(output: Any) -> float:
        arr = np.asarray(output)
        if arr.ndim == 2 and arr.shape[0] == 1:
            if arr.shape[1] == 1:
                return float(arr[0, 0])
            return float(arr[0, -1])
        if arr.ndim == 1:
            return float(arr[-1])
        flat = arr.reshape(-1)
        return float(flat[-1])

    def calibrate(self, raw_probability: float) -> float:
        raw = min(max(float(raw_probability), 1e-7), 1.0 - 1e-7)
        logit = math.log(raw / (1.0 - raw))
        return _sigmoid(self._platt_coef * logit + self._platt_intercept)

    def score(self, features: dict[str, float]) -> dict[str, Any]:
        """Run ONNX scoring + calibration + expected-loss policy routing."""
        if not self.model_loaded or self._session is None:
            raise ModelUnavailableError(
                "Fraud model is not loaded. Run: python -m ml.generate_and_train"
            )
        vector = np.asarray(
            [[float(features.get(column, 0.0)) for column in self.feature_columns]],
            dtype=np.float32,
        )
        import time

        started = time.perf_counter_ns()
        outputs = self._session.run(None, {self._input_name: vector})
        inference_ms = (time.perf_counter_ns() - started) / 1_000_000.0
        raw_probability = self._raw_probability(outputs[self._output_index])
        fraud_probability = self.calibrate(raw_probability)
        amount = float(features.get("amount", 0.0))
        expected_loss = fraud_probability * amount

        with self._policy_lock:
            policy = dict(self.policy)
        if (
            fraud_probability >= policy["block_prob"]
            or expected_loss >= policy["block_expected_loss_inr"]
        ):
            decision = "BLOCKED"
        elif fraud_probability >= policy["hold_prob"]:
            decision = "HELD"
        else:
            decision = "SETTLED"

        reasons: list[dict[str, Any]] = []
        if decision in {"HELD", "BLOCKED"}:
            try:
                reasons = self._top_reasons(features)
            except Exception as exc:  # noqa: BLE001 - never fail a payment on XAI
                logger.warning("SHAP attribution failed; continuing without reasons: %s", exc)
                reasons = []

        return {
            "raw_prob": float(raw_probability),
            "fraud_prob": float(fraud_probability),
            "expected_loss_inr": round(float(expected_loss), 2),
            "decision": decision,
            "inference_ms": float(inference_ms),
            "top_reasons": reasons,
            "policy": policy,
        }

    def _get_lgbm_model(self) -> Any:
        if self._lgbm_model is None:
            import joblib

            model_path = self.model_dir / "lgbm_model.joblib"
            if not model_path.exists():
                raise ModelUnavailableError("lgbm_model.joblib missing for SHAP")
            self._lgbm_model = joblib.load(model_path)
        return self._lgbm_model

    def _get_explainer(self) -> None:
        if self._explainer_disabled:
            raise ModelUnavailableError("shap.TreeExplainer disabled after previous failure")
        model = self._get_lgbm_model()
        if self._explainer is None:
            try:
                import shap

                self._explainer = shap.TreeExplainer(model)
                self._explainer_kind = "shap.TreeExplainer"
            except Exception:
                self._explainer_disabled = True
                raise

    def _top_reasons(self, features: dict[str, float]) -> list[dict[str, Any]]:
        with self._shap_lock:
            vector = np.asarray(
                [[float(features.get(column, 0.0)) for column in self.feature_columns]],
                dtype=np.float64,
            )
            row: np.ndarray
            try:
                self._get_explainer()
                values = self._explainer.shap_values(vector)
                row = self._extract_shap_row(values)
                source = self._explainer_kind
            except Exception as exc:  # noqa: BLE001 - native LightGBM TreeSHAP fallback
                logger.warning(
                    "shap.TreeExplainer unavailable (%s); using LightGBM pred_contrib TreeSHAP",
                    exc,
                )
                model = self._get_lgbm_model()
                contrib = model.booster_.predict(vector, pred_contrib=True)
                arr = np.asarray(contrib)
                if arr.ndim == 2:
                    row = np.asarray(arr[0, :-1], dtype=np.float64)
                elif arr.ndim == 3:
                    row = np.asarray(arr[0, :, -1][:-1], dtype=np.float64)
                else:
                    row = np.asarray(arr[:-1], dtype=np.float64)
                source = "lightgbm.pred_contrib"

        contributions = []
        for column, impact, value in zip(self.feature_columns, row, vector[0]):
            impact_f = float(impact)
            contributions.append(
                {
                    "feature": column,
                    "label": FEATURE_LABELS.get(column, column.replace("_", " ").title()),
                    "value": round(float(value), 6),
                    "shap_impact": round(impact_f, 6),
                    "direction": "increases_risk" if impact_f >= 0 else "reduces_risk",
                    "explainer": source,
                }
            )
        contributions.sort(key=lambda item: abs(item["shap_impact"]), reverse=True)
        return contributions[:3]

    @staticmethod
    def _extract_shap_row(values: Any) -> np.ndarray:
        if isinstance(values, list):
            if len(values) >= 2:
                values = values[1]
            else:
                values = values[0]
        arr = np.asarray(values)
        if arr.ndim == 3:
            if arr.shape[2] >= 2:
                return np.asarray(arr[0, :, 1], dtype=np.float64)
            return np.asarray(arr[0, :, 0], dtype=np.float64)
        if arr.ndim == 2:
            return np.asarray(arr[0], dtype=np.float64)
        if arr.ndim == 1:
            return np.asarray(arr, dtype=np.float64)
        raise ValueError(f"Unsupported SHAP shape: {arr.shape}")

    @staticmethod
    def _validate_policy(policy: dict[str, float]) -> None:
        hold = float(policy["hold_prob"])
        block = float(policy["block_prob"])
        if not 0.0 < hold < 1.0 or not 0.0 < block <= 1.0:
            raise ValueError("Probabilities must be in (0, 1)")
        if block < hold:
            raise ValueError("block_prob must be greater than or equal to hold_prob")
        if float(policy["block_expected_loss_inr"]) < 0:
            raise ValueError("block_expected_loss_inr must be non-negative")
        if float(policy["fp_friction_inr"]) < 0:
            raise ValueError("fp_friction_inr must be non-negative")

    def get_policy(self) -> dict[str, float]:
        with self._policy_lock:
            return dict(self.policy)

    def set_policy(
        self,
        hold_prob: float | None = None,
        block_prob: float | None = None,
        block_expected_loss_inr: float | None = None,
        fp_friction_inr: float | None = None,
    ) -> dict[str, float]:
        with self._policy_lock:
            candidate = dict(self.policy)
            if hold_prob is not None:
                candidate["hold_prob"] = float(hold_prob)
            if block_prob is not None:
                candidate["block_prob"] = float(block_prob)
            if block_expected_loss_inr is not None:
                candidate["block_expected_loss_inr"] = float(block_expected_loss_inr)
            if fp_friction_inr is not None:
                candidate["fp_friction_inr"] = float(fp_friction_inr)
            self._validate_policy(candidate)
            self.policy = candidate
            return dict(self.policy)

    def health(self) -> dict[str, Any]:
        metrics = self.meta.get("metrics", {}) if self.meta else {}
        benchmark = self.meta.get("benchmark", {}) if self.meta else {}
        return {
            "loaded": self.model_loaded,
            "pr_auc": metrics.get("pr_auc"),
            "roc_auc": metrics.get("roc_auc"),
            "onnx_p50_ms": benchmark.get("onnx_p50_ms"),
            "onnx_p95_ms": benchmark.get("onnx_p95_ms"),
            "lightgbm_p95_ms": benchmark.get("lightgbm_p95_ms"),
            "speedup_p95": benchmark.get("speedup_p95"),
            "calibration": self.meta.get("calibration"),
            "feature_count": len(self.feature_columns),
        }
