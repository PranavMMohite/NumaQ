"""Configuration loading for NumaQ.

The application is deliberately env-first: every cloud connector is optional and
the service degrades to a local adapter when a URL is absent or unreachable.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[1]
load_dotenv(ROOT_DIR / ".env")


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def _optional_float(name: str) -> float | None:
    raw = _env(name)
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _env_int(name: str, default: int) -> int:
    raw = _env(name, str(default))
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _resolve(path_value: str, default: str) -> Path:
    path = Path(path_value or default)
    if not path.is_absolute():
        path = ROOT_DIR / path
    return path


@dataclass(frozen=True)
class Settings:
    app_env: str
    log_level: str
    database_url: str
    redis_url: str
    rabbitmq_url: str
    sqlite_path: Path
    model_dir: Path
    hold_prob: float | None
    block_prob: float | None
    block_expected_loss_inr: float | None
    fp_friction_inr: float | None
    worker_prefetch: int
    root_dir: Path

    @classmethod
    def load(cls) -> "Settings":
        return cls(
            app_env=_env("APP_ENV", "development"),
            log_level=_env("LOG_LEVEL", "INFO").upper(),
            database_url=_env("DATABASE_URL"),
            redis_url=_env("REDIS_URL"),
            rabbitmq_url=_env("RABBITMQ_URL"),
            sqlite_path=_resolve(_env("SQLITE_PATH"), "data/numaq.db"),
            model_dir=_resolve(_env("MODEL_DIR"), "ml/artifacts"),
            hold_prob=_optional_float("HOLD_PROB"),
            block_prob=_optional_float("BLOCK_PROB"),
            block_expected_loss_inr=_optional_float("BLOCK_EXPECTED_LOSS_INR"),
            fp_friction_inr=_optional_float("FP_FRICTION_INR"),
            worker_prefetch=_env_int("WORKER_PREFETCH", 16),
            root_dir=ROOT_DIR,
        )

    @property
    def frontend_dist(self) -> Path:
        return self.root_dir / "frontend" / "dist"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings.load()
