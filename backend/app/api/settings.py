"""设置 API：Provider 能力清单 + 键值设置 + 仪表盘聚合。"""
from __future__ import annotations

import os
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import breaker as breaker_mod
from ..database import get_db
from ..models import Acquisition, Event, Setting, Task
from ..providers import provider_meta
from ..schemas import DashboardOut, SettingIn, SettingOut

router = APIRouter(prefix="/api", tags=["settings"])


@router.get("/providers")
def providers():
    return provider_meta()


@router.get("/settings", response_model=list[SettingOut])
def list_settings(db: Session = Depends(get_db)):
    return db.query(Setting).all()


@router.get("/settings/{key}")
def get_setting(key: str, db: Session = Depends(get_db)):
    row = db.query(Setting).filter(Setting.key == key).first()
    return row.value if row else None


@router.put("/settings/{key}")
def set_setting(key: str, payload: SettingIn, db: Session = Depends(get_db)):
    row = db.query(Setting).filter(Setting.key == key).first()
    if not row:
        row = Setting(key=key, value=payload.value)
        db.add(row)
    else:
        row.value = payload.value
    db.commit()
    # 邮箱检查周期改动后立即重排调度，无需重启容器
    if key == "mail_check_interval":
        try:
            from ..engine import reschedule_mail_job
            reschedule_mail_job()
        except Exception:  # noqa: BLE001 调度器未启动时忽略
            pass
    return {"ok": True, "key": key, "value": payload.value}


@router.get("/dashboard", response_model=DashboardOut)
def dashboard(db: Session = Depends(get_db)):
    tasks = db.query(Task).order_by(Task.id).all()
    state = breaker_mod.get_state(db)
    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_wins = db.query(Acquisition).filter(Acquisition.ts >= today).count()
    total_wins = db.query(Acquisition).count()
    recent = db.query(Event).order_by(Event.id.desc()).limit(12).all()

    return DashboardOut(
        active_tasks=sum(1 for t in tasks if t.enabled),
        running_tasks=sum(1 for t in tasks if t.status == "running"),
        idle_tasks=sum(1 for t in tasks if t.status == "idle"),
        today_wins=today_wins,
        total_wins=total_wins,
        monthly_cost=state.monthly_cost,
        budget_limit=state.budget_limit,
        breaker_armed=state.armed,
        breaker_tripped=state.tripped,
        container={
            "memory_limit": "1 GB",
            "disk": "auto",
            "uptime": os.times().elapsed,
            "server_time": datetime.now().isoformat(timespec="seconds"),
        },
        recent_events=recent,
        tasks=tasks,
    )
