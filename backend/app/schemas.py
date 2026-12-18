"""Pydantic v2 请求/响应模型。"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ORMModel(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class AccountIn(BaseModel):
    provider: str
    name: str
    enabled: bool = True
    credentials: dict[str, Any] = Field(default_factory=dict)
    note: str = ""


class AccountOut(ORMModel):
    id: int
    provider: str
    name: str
    enabled: bool
    note: str
    created_at: datetime
    credential_keys: list[str] = Field(default_factory=list)


class TaskIn(BaseModel):
    name: str
    provider: str
    account_id: int | None = None
    enabled: bool = True
    config: dict[str, Any] = Field(default_factory=dict)
    interval_sec: int = 60


class TaskUpdate(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    config: dict[str, Any] | None = None
    interval_sec: int | None = None
    account_id: int | None = None


class TaskOut(ORMModel):
    id: int
    name: str
    provider: str
    account_id: int | None
    enabled: bool
    config: dict[str, Any]
    status: str
    interval_sec: int
    last_run: datetime | None
    attempts: int
    wins: int
    errors: int
    last_error: str
    cooldown_until: datetime | None = None
    consecutive_rate_limits: int = 0


class EventOut(ORMModel):
    id: int
    ts: datetime
    level: str
    task_id: int | None
    provider: str
    message: str
    data: dict[str, Any]


class AcquisitionOut(ORMModel):
    id: int
    ts: datetime
    task_id: int | None
    provider: str
    shape: str
    region: str
    identifier: str
    detail: dict[str, Any]


class BreakerOut(ORMModel):
    armed: bool
    tripped: bool
    tripped_at: datetime | None
    reason: str
    dry_run: bool
    budget_limit: float
    monthly_cost: float
    last_budget_check: datetime | None
    last_mail_check: datetime | None


class BreakerUpdate(BaseModel):
    armed: bool | None = None
    dry_run: bool | None = None
    budget_limit: float | None = None


class SettingIn(BaseModel):
    value: Any


class SettingOut(ORMModel):
    key: str
    value: Any


class DashboardOut(BaseModel):
    active_tasks: int
    running_tasks: int
    idle_tasks: int
    today_wins: int
    total_wins: int
    monthly_cost: float
    budget_limit: float
    breaker_armed: bool
    breaker_tripped: bool
    container: dict[str, Any]
    recent_events: list[EventOut]
    tasks: list[TaskOut]
