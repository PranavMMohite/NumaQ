"""Pydantic contracts for the NumaQ API and queue payloads."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

VPA_RE = re.compile(r"^[A-Za-z0-9._-]{2,64}@[A-Za-z][A-Za-z0-9]{1,30}$")


class PaymentWebhook(BaseModel):
    """Canonical UPI payment event accepted by the webhook and the worker."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    idempotency_key: str | None = Field(default=None, min_length=8, max_length=128)
    sender_vpa: str = Field(min_length=5, max_length=100)
    receiver_vpa: str = Field(min_length=5, max_length=100)
    amount_inr: float = Field(gt=0, le=1_000_000, description="Payment amount in INR")
    city_code: str = Field(min_length=2, max_length=32)
    device_id: str = Field(default="unregistered-device", min_length=3, max_length=128)
    timestamp: datetime | None = None
    narration: str | None = Field(default=None, max_length=240)

    @field_validator("sender_vpa", "receiver_vpa")
    @classmethod
    def validate_vpa(cls, value: str) -> str:
        if not VPA_RE.match(value):
            raise ValueError("must be a valid UPI VPA, e.g. name@okhdfcbank")
        return value.lower()

    @field_validator("city_code")
    @classmethod
    def normalize_city(cls, value: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9 _-]", "", value).strip().upper()
        if not cleaned:
            raise ValueError("city_code cannot be empty")
        return cleaned

    @field_validator("timestamp")
    @classmethod
    def normalize_timestamp(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @model_validator(mode="after")
    def validate_transfer(self) -> "PaymentWebhook":
        if self.sender_vpa == self.receiver_vpa:
            raise ValueError("sender_vpa and receiver_vpa must differ")
        return self


class PolicyUpdate(BaseModel):
    hold_prob: float | None = Field(default=None, ge=0.05, le=0.95)
    block_prob: float | None = Field(default=None, ge=0.05, le=0.99)
    block_expected_loss_inr: float | None = Field(default=None, ge=0, le=1_000_000)
    fp_friction_inr: float | None = Field(default=None, ge=0, le=10_000)


class SimulateResponse(BaseModel):
    scenario: str
    accepted: int
    duplicates: int = 0
    detail: str


class TransactionQuery(BaseModel):
    limit: int = Field(default=50, ge=1, le=500)
    status: Literal["SETTLED", "HELD", "BLOCKED", "DLQ"] | None = None


class HealthResponse(BaseModel):
    status: str
    service: str
    mode: dict[str, str]
    model_loaded: bool
    timestamp: str
    model: dict[str, Any] | None = None


class DLQRetryResponse(BaseModel):
    retried: int
    cleared: int


class ApiMessage(BaseModel):
    status: str
    detail: str | None = None
