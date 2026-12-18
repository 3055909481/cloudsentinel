"""调度引擎：APScheduler 驱动所有抢机任务 + 预算/邮箱周期检查。

在 FastAPI lifespan 中启动/关闭。所有任务执行都包一层熔断检查：
熔断触发时，引擎不再执行任何抢机尝试。
"""
from __future__ import annotations

import random
import time
from datetime import datetime, timedelta

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy.orm import Session

from . import breaker, config, mailwatch
from .database import SessionLocal
from .events import emit
from .models import Account, BreakerState, Task
from .providers import get_provider
from .security import decrypt_json

_scheduler: BackgroundScheduler | None = None
JOB_PREFIX = "grab:"
BUDGET_JOB = "system:budget"
MAIL_JOB = "system:mail"


def _is_tripped(db: Session) -> bool:
    state = db.query(BreakerState).first()
    return bool(state and state.tripped)


def run_task_once(task_id: int, force: bool = False) -> None:
    """执行一次抢机任务（供调度器与手动触发共用）。

    force=True 时忽略 enabled/paused，用于面板「执行」按钮手动触发；
    熔断与限流冷却仍然尊重，避免手动操作绕过安全机制。
    """
    db = SessionLocal()
    try:
        task = db.query(Task).filter(Task.id == task_id).first()
        if not task or (not force and (not task.enabled or task.status == "paused")):
            return
        if _is_tripped(db):
            return
        # 限流退避：冷却期内跳过，不消耗 API 调用
        if task.cooldown_until and task.cooldown_until > datetime.now():
            return
        if task.cooldown_until:
            # 冷却已结束，重置
            task.cooldown_until = None
            db.commit()

        account = None
        if task.account_id:
            account = db.query(Account).filter(Account.id == task.account_id).first()
        creds = decrypt_json(account.credentials) if account else {}
        provider = get_provider(task.provider)

        task.status = "running"
        task.last_run = datetime.now()
        db.commit()

        result = provider.attempt(task, account, creds)

        task.attempts += 1
        task.last_run = datetime.now()
        kind = getattr(result, "kind", "unknown") or "unknown"

        if result.won:
            task.wins += 1
            task.status = "won"
            task.consecutive_rate_limits = 0
            from .models import Acquisition

            acq = result.acquisition or {}
            db.add(Acquisition(
                task_id=task.id,
                provider=task.provider,
                shape=acq.get("shape", ""),
                region=acq.get("region", ""),
                identifier=acq.get("identifier", ""),
                detail=acq.get("detail", {}),
            ))
            notifier_win(task, provider, result, account)
            # 抢到后自动停用该任务，防止重复创建
            task.enabled = False
            emit("success", f"任务「{task.name}」抢到目标，已自动停用", provider=task.provider, task_id=task.id)

        elif kind == "rate_limit":
            # 命中 429：指数退避冷却，本轮不再尝试其他配置
            task.consecutive_rate_limits += 1
            base = getattr(result, "cooldown_sec", 0) or 900
            # 连续限流时冷却翻倍（15m → 30m → 60m，封顶 4 小时）
            factor = 2 ** min(task.consecutive_rate_limits - 1, 3)
            cooldown = min(base * factor, 4 * 3600)
            task.cooldown_until = datetime.now() + timedelta(seconds=cooldown)
            task.status = "idle"
            task.last_error = f"API 限流，冷却 {cooldown // 60} 分钟"
            emit("danger", f"任务「{task.name}」被限流（第 {task.consecutive_rate_limits} 次），冷却 {cooldown // 60} 分钟",
                 provider=task.provider, task_id=task.id)

        elif kind == "fatal":
            # 认证/参数错误：对所有规格都一样，立即停用任务
            task.errors += 1
            task.status = "error"
            task.enabled = False
            task.last_error = result.message[:300]
            emit("danger", f"任务「{task.name}」致命错误已停用：{result.message[:120]}",
                 provider=task.provider, task_id=task.id)

        elif kind == "quota":
            # 配额限制：只针对当前规格，不惩罚任务，快速跳过
            task.errors += 1
            task.status = "idle"
            task.last_error = f"配额限制（可换更小规格）：{result.message[:200]}"
            emit("warning", f"任务「{task.name}」配额超限，建议换更小规格：{result.message[:100]}",
                 provider=task.provider, task_id=task.id)

        elif result.in_stock:
            task.status = "idle"
            task.consecutive_rate_limits = 0
            emit("warning", f"任务「{task.name}」检测到有货：{result.message}", provider=task.provider, task_id=task.id)
            notifier_stock(task, result)

        elif result.ok:
            # capacity / unknown：正常无货，重置限流计数
            task.status = "idle"
            task.last_error = ""
            task.consecutive_rate_limits = 0
        else:
            task.errors += 1
            task.status = "error"
            task.last_error = result.message[:300]
            emit("warning", f"任务「{task.name}」失败：{result.message[:120]}", provider=task.provider, task_id=task.id)

        db.commit()
    except Exception as exc:  # noqa: BLE001
        emit("danger", f"任务 {task_id} 执行异常：{str(exc)[:200]}", task_id=task_id)
        try:
            task = db.query(Task).filter(Task.id == task_id).first()
            if task:
                task.status = "error"
                task.last_error = str(exc)[:300]
                db.commit()
        except Exception:  # noqa: BLE001
            pass
    finally:
        db.close()


def notifier_win(task: Task, provider, result, account) -> None:
    from . import notifier

    notifier.notify(
        f"抢到了！{task.name}",
        f"Provider：{provider.label}\n详情：{result.message}\n时间：{datetime.now()}",
    )


def notifier_stock(task: Task, result) -> None:
    from . import notifier

    # 补货通知走冷却，由任务配置控制频率；此处直接发，调度间隔天然限频
    notifier.notify(
        f"有货提醒：{task.name}",
        f"{result.message}\n时间：{datetime.now()}",
    )


def check_budget_job() -> None:
    """周期预算核对：遍历 Oracle 账号，任一超预算即熔断。"""
    db = SessionLocal()
    try:
        if _is_tripped(db):
            return
        state = db.query(BreakerState).first()
        limit = state.budget_limit if state else 0.70
        accounts = db.query(Account).filter(Account.provider == "oracle", Account.enabled.is_(True)).all()
        from .providers.oracle import OracleProvider
        from .security import decrypt_json

        op = OracleProvider()
        max_cost = 0.0
        for acc in accounts:
            creds = decrypt_json(acc.credentials)
            try:
                compartment = creds.get("compartment_ocid") or creds.get("tenancy_ocid")
                cost, over = op.check_budget(creds, compartment, limit)
                max_cost = max(max_cost, cost)
                if over:
                    reason = f"账号 {acc.name} 本月费用 ${cost:.2f} 超过预算 ${limit:.2f}"
                    emit("danger", reason, provider="oracle")
                    breaker.trip(reason, source="budget")
                    break
            except Exception as exc:  # noqa: BLE001
                emit("warning", f"预算核对异常 {acc.name}：{str(exc)[:150]}", provider="oracle")
        if state:
            state.monthly_cost = max_cost
            state.last_budget_check = datetime.now()
            db.commit()
    finally:
        db.close()


def check_mail_job() -> None:
    db = SessionLocal()
    try:
        if _is_tripped(db):
            return
    finally:
        db.close()
    mailwatch.check_mail()


def sync_jobs() -> None:
    """根据数据库中任务配置，增删调度器 job。"""
    if _scheduler is None:
        return
    db = SessionLocal()
    try:
        desired = {JOB_PREFIX + str(t.id): t for t in db.query(Task).all()}
        current = {j.id for j in _scheduler.get_jobs()}
        for job_id, job in ((j.id, j) for j in _scheduler.get_jobs()):
            if job_id.startswith(JOB_PREFIX) and job_id not in desired:
                _scheduler.remove_job(job_id)
        for job_id, task in desired.items():
            # Oracle 任务间隔下限 120 秒（社区实测安全下限），并叠加随机抖动
            interval = max(5, task.interval_sec or 60)
            if task.provider == "oracle":
                interval = max(120, interval)
                jitter = min(300, int((task.config or {}).get("jitter_sec", 30) or 0))
                interval += random.randint(0, jitter)
            if job_id in current:
                _scheduler.reschedule_job(job_id, trigger="interval", seconds=interval)
            else:
                if task.enabled:
                    _scheduler.add_job(
                        run_task_once,
                        trigger="interval",
                        seconds=interval,
                        args=[task.id],
                        id=job_id,
                        replace_existing=True,
                        next_run_time=datetime.now(),
                    )
    finally:
        db.close()


def start() -> None:
    global _scheduler
    if _scheduler is not None:
        return
    _scheduler = BackgroundScheduler(
        executors={"default": ThreadPoolExecutor(8)},
        job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 60},
    )
    _scheduler.add_job(
        check_budget_job, "interval", seconds=config.BUDGET_CHECK_INTERVAL, id=BUDGET_JOB,
        next_run_time=datetime.now(),
    )
    _scheduler.add_job(
        check_mail_job, "interval", seconds=config.MAIL_CHECK_INTERVAL, id=MAIL_JOB,
        next_run_time=datetime.now(),
    )
    sync_jobs()
    _scheduler.start()
    emit("info", "调度引擎已启动", provider="system")


def stop() -> None:
    global _scheduler
    if _scheduler is not None:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        emit("info", "调度引擎已停止", provider="system")


def trigger_now(task_id: int) -> None:
    """手动立即执行一次（异步），force=True 忽略暂停状态。"""
    if _scheduler is not None:
        _scheduler.add_job(
            run_task_once, "date", args=[task_id, True],
            id=f"manual:{task_id}:{time.time()}",
        )
    else:
        # 调度器未启动时直接同步执行，避免按钮看起来"没反应"
        run_task_once(task_id, force=True)
