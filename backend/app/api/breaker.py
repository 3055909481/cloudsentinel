"""熔断中心 API。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import breaker as breaker_mod
from ..database import get_db
from ..models import BreakerState
from ..schemas import BreakerOut, BreakerUpdate

router = APIRouter(prefix="/api/breaker", tags=["breaker"])


@router.get("", response_model=BreakerOut)
def get_breaker(db: Session = Depends(get_db)):
    return breaker_mod.get_state(db)


@router.put("", response_model=BreakerOut)
def update_breaker(payload: BreakerUpdate, db: Session = Depends(get_db)):
    state = db.query(BreakerState).first()
    if not state:
        state = BreakerState()
        db.add(state)
    data = payload.model_dump(exclude_unset=True)
    for k, v in data.items():
        if v is not None:
            setattr(state, k, v)
    db.commit()
    db.refresh(state)
    return state


@router.post("/trip")
def trip(reason: str = "手动触发", source: str = "manual"):
    fired = breaker_mod.trip(reason, source)
    return {"ok": fired, "tripped": True if fired else breaker_mod.get_state().tripped}


@router.post("/reset")
def reset():
    ok = breaker_mod.reset()
    return {"ok": ok}


@router.post("/test-email")
def test_email():
    from .. import notifier

    sent = notifier.notify(
        "云猎哨兵 · 测试邮件",
        "这是一封测试邮件。如果你收到，说明邮件通知通道配置正确。",
    )
    return {"ok": sent}
