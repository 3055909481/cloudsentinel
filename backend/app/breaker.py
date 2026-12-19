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


def _setting_bool(key: str, default: bool) -> bool:
    """读取布尔设置项，兼容 {"value": ...} 页面格式。"""
    from .models import Setting

    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == key).first()
        if row is None or row.value is None:
            return default
        val = row.value
        if isinstance(val, dict) and "value" in val:
            val = val.get("value")
        if isinstance(val, bool):
            return val
        return str(val).lower() in ("true", "1", "yes", "on")
    finally:
        db.close()


def _setting_number(key: str, default: int) -> int:
    """读取数值设置项，兼容 {"value": ...} 页面格式与字符串。"""
    from .models import Setting

    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == key).first()
        if row is None or row.value is None:
            return default
        val = row.value
        if isinstance(val, dict) and "value" in val:
            val = val.get("value")
        try:
            return int(val)
        except (TypeError, ValueError):
            return default
    finally:
        db.close()


def is_dry_run(db: Session | None = None) -> bool:
    """统一读取演练模式开关：以 BreakerState.dry_run 为准（回退环境变量 DRY_RUN）。"""
    from . import config

    own = db is None
    session = db or SessionLocal()
    try:
        state = session.query(BreakerState).first()
        if state is not None and state.dry_run is not None:
            return bool(state.dry_run)
        return bool(config.DRY_RUN)
    finally:
        if own:
            session.close()


def trip_budget(reason: str, oracle_accounts: list[Account], creds_map: dict[int, dict]) -> dict:
    """预算超支的区分处理（方案 B），不触发全局熔断锁死。

    由预算检查 job 调用：付费机按开关停对应实例，免费 ARM 超额则停最新，
    AMD 保留。返回可序列化的处理摘要供事件与邮件使用。邮件/手动熔断仍走 trip()。
    """
    import time as _time
    from .models import Setting
    from .providers.oracle import OracleProvider

    stop_paid = _setting_bool("stop_paid_on_budget", True)
    dry_run = is_dry_run()
    summary: dict = {"stop_paid": stop_paid, "dry_run": dry_run, "accounts": []}

    # 冷却：区分处理后一段时间内不重复停机（可配，默认 3600 秒）
    cooldown = _setting_number("budget_action_cooldown", 3600)
    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == "budget_action_at").first()
        last = 0.0
        if row and row.value:
            val = row.value.get("value") if isinstance(row.value, dict) else row.value
            try:
                last = float(val)
            except (TypeError, ValueError):
                last = 0.0
        if _time.time() - last < cooldown:
            remain = int(cooldown - (_time.time() - last))
            emit("info", f"预算区分处理冷却中，{remain} 秒内不重复停机", provider="breaker")
            summary["cooldown"] = remain
            return summary
        if row is None:
            row = Setting(key="budget_action_at", value={"value": _time.time()})
            db.add(row)
        else:
            row.value = {"value": _time.time()}
        db.commit()
    finally:
        db.close()

    for acc in oracle_accounts:
        creds = creds_map.get(acc.id, {})
        item: dict = {"account": acc.name}
        if dry_run:
            item["dry_run"] = True
            emit("warning", f"[演练] 预算区分停机（账号 {acc.name}）：{reason}", provider="breaker")
            summary["accounts"].append(item)
            continue
        try:
            provider = OracleProvider()
            res = provider.selective_stop_for_budget(creds, stop_paid, account_id=acc.id)
            item.update(res)
            stopped = len(res["paid_stopped"]) + len(res["arm_stopped"])
            emit("warning",
                 f"预算区分停机（{acc.name}）：付费停 {len(res['paid_stopped'])} 台、"
                 f"ARM 停 {len(res['arm_stopped'])} 台（剩余 {res['arm_ocpu']}C/{res['arm_mem']}G）、"
                 f"AMD 保留 {res['amd_kept']} 台", provider="breaker")
            summary["accounts"].append(item)
        except Exception as exc:  # noqa: BLE001
            emit("danger", f"预算区分停机失败 {acc.name}：{str(exc)[:200]}", provider="breaker")
            item["error"] = str(exc)[:200]
            summary["accounts"].append(item)

    # 邮件告警（不锁死熔断状态）
    notifier.notify(
        "【预算超支】云猎哨兵已按策略停机",
        f"触发原因：{reason}\n"
        f"付费机停机：{'开启' if stop_paid else '关闭（仅告警）'}\n"
        f"处理详情：{summary}\n"
        f"时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n\n"
        "AMD 免费机已保留；ARM 停最新的以回到 4C/24G 额度内。"
        "如需恢复或调整策略，请登录控制台。",
    )
    return summary


def stop_all_accounts() -> int:
    """停止所有 Provider 账号下运行中的实例（不动任务/熔断状态）。供流量阶梯调用。"""
    db = SessionLocal()
    try:
        from .security import decrypt_json

        total = 0
        for acc in db.query(Account).filter(Account.enabled.is_(True)).all():
            try:
                provider = get_provider(acc.provider)
                creds = decrypt_json(acc.credentials)
                total += provider.stop_all(acc, creds)
            except Exception as exc:  # noqa: BLE001
                emit("danger", f"流量阶梯停机失败 {acc.name}：{str(exc)[:200]}", provider="breaker")
        return total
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
