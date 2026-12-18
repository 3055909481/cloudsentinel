"""全局熔断中心。

双触发（预算 API / 邮箱关键词）汇入 trip()。
熔断动作：停止所有 Provider 实例 + 暂停所有任务 + 邮件告警 + 状态锁死。
恢复必须人工确认（reset），防止邮件延迟导致误恢复。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from . import notifier
from .database import SessionLocal
from .events import emit
from .models import Account, BreakerState, Task
from .providers import get_provider


def get_state(db: Session | None = None) -> BreakerState:
    own = db is None
    session = db or SessionLocal()
    try:
        state = session.query(BreakerState).first()
        if state is None:
            state = BreakerState()
            session.add(state)
            session.commit()
            session.refresh(state)
        session.expunge(state)
        return state
    finally:
        if own:
            session.close()


def trip(reason: str, source: str = "manual") -> bool:
    """触发熔断。返回是否实际执行（已熔断或未布防时返回 False）。"""
    db = SessionLocal()
    try:
        state = db.query(BreakerState).first()
        if state is None:
            state = BreakerState()
            db.add(state)
            db.commit()
        if state.tripped:
            return False
        if not state.armed:
            emit("warning", f"收到熔断信号但未布防，忽略：{reason}", provider="breaker")
            return False

        dry_run = state.dry_run
        state.tripped = True
        state.tripped_at = datetime.now()
        state.reason = f"[{source}] {reason}"
        db.commit()

        emit("danger", f"熔断已触发（{source}）：{reason}", provider="breaker")

        if dry_run:
            emit("warning", "DRY_RUN 演练模式：不执行真实停机", provider="breaker")
            notifier.notify(
                "【演练】云猎哨兵熔断触发",
                f"演练模式，未真实停机。\n原因：{reason}\n来源：{source}",
            )
            return True

        # 1) 停止所有实例
        accounts = db.query(Account).filter(Account.enabled.is_(True)).all()
        from .security import decrypt_json

        total_stopped = 0
        for acc in accounts:
            try:
                provider = get_provider(acc.provider)
                creds = decrypt_json(acc.credentials)
                stopped = provider.stop_all(acc, creds)
                total_stopped += stopped
            except Exception as exc:  # noqa: BLE001
                emit("danger", f"熔断停机失败 {acc.name}：{str(exc)[:200]}", provider="breaker")

        # 2) 暂停所有任务
        tasks = db.query(Task).filter(Task.enabled.is_(True)).all()
        for t in tasks:
            t.enabled = False
            t.status = "paused"
        db.commit()
        emit("warning", f"熔断完成：停止 {total_stopped} 个实例，暂停 {len(tasks)} 个任务", provider="breaker")

        # 3) 邮件告警
        notifier.notify(
            "【紧急】预算超支，已停止所有机器",
            f"触发原因：{reason}\n触发来源：{source}\n"
            f"停止实例：{total_stopped} 个\n暂停任务：{len(tasks)} 个\n"
            f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
            "如需恢复，请登录控制台手动解除熔断。",
        )
        return True
    finally:
        db.close()


def reset(db: Session | None = None) -> bool:
    """人工解除熔断。解除后任务仍处于暂停状态，需用户逐个重新启用。"""
    own = db is None
    session = db or SessionLocal()
    try:
        state = session.query(BreakerState).first()
        if state is None:
            return False
        state.tripped = False
        state.tripped_at = None
        state.reason = ""
        session.commit()
        emit("success", "熔断已人工解除，任务仍处于暂停状态，请确认后逐个启用", provider="breaker")
        return True
    finally:
        if own:
            session.close()
