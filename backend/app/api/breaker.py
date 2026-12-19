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
def test_email(channel: str | None = None):
    """测试通知渠道：不传 channel 测试全部已启用渠道，也可指定 email/telegram/bark/webhook。"""
    from .. import notifier

    return notifier.test_notifications(channel)


@router.get("/mail-status")
def mail_status():
    """邮箱监控健康状态：上次成功时间、连续失败、退避剩余、是否健康。"""
    from .. import mailwatch

    return mailwatch.get_status()


@router.post("/check-mail-now")
def check_mail_now():
    """手动立即执行一次邮箱扫描（忽略退避），返回本次结果。

    供面板「立即检查」按钮使用，验证邮箱通道是否正常。
    """
    from .. import mailwatch

    # 临时清除退避，强制检查一次；检查逻辑内部会自行重建退避状态
    mailwatch._skip_until = 0.0
    return mailwatch.check_mail()


@router.post("/diagnose-mail")
def diagnose_mail():
    """分阶段诊断 IMAP 连接（连接/ID/登录/收件箱），不影响退避与熔断状态。"""
    from .. import mailwatch

    return mailwatch.diagnose_imap()
