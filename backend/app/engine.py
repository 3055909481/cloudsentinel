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
from .models import Account, BreakerState, Setting, Task, TaskRun
from .providers import get_provider
from .security import decrypt_json

_scheduler: BackgroundScheduler | None = None
JOB_PREFIX = "grab:"
BUDGET_JOB = "system:budget"
MAIL_JOB = "system:mail"
CLOUD_JOB = "system:cloud"
CLEANUP_JOB = "system:cleanup"
INTEL_JOB = "system:intel"
_job_base_intervals: dict[str, int] = {}


def _setting_int(db: Session, key: str, default: int) -> int:
    """读取整数设置项，兼容 {"value": ...} 页面格式。"""
    row = db.query(Setting).filter(Setting.key == key).first()
    if not row or row.value is None:
        return default
    val = row.value
    if isinstance(val, dict) and "value" in val:
        val = val.get("value")
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _is_tripped(db: Session) -> bool:
    state = db.query(BreakerState).first()
    return bool(state and state.tripped)


def run_task_once(task_id: int, force: bool = False) -> dict:
    """执行一次抢机任务（供调度器与手动触发共用），返回结构化结果。

    force=True 时忽略 enabled/paused，用于面板「执行」按钮手动触发；
    熔断与限流冷却仍然尊重，避免手动操作绕过安全机制。

    返回 dict 字段：
      ran       是否真正调用了 provider.attempt
      status    won / in_stock / no_stock / rate_limit / fatal / quota /
                error / skipped:missing|disabled|breaker|cooldown
      kind      AttemptResult.kind（跳过时为对应 skip 类型）
      message   面向用户的中文结果说明
      detail    结构化详情（容量探测状态、实例 ID 等）
      task_id / attempts / wins / last_error
    """
    import time as _time
    _started = _time.monotonic()
    result: dict = {
        "task_id": task_id, "ran": False, "status": "skipped", "kind": "skipped",
        "message": "", "detail": {}, "attempts": 0, "wins": 0, "last_error": "",
    }
    db = SessionLocal()
    task = None

    def _skip(status: str, message: str, *, level: str = "info", kind: str = "skipped", detail=None) -> dict:
        """统一处理跳过分支：写结果；手动触发时额外留痕事件。"""
        result.update(status=status, kind=kind, message=message, detail=detail or {})
        result["attempts"] = task.attempts if task else 0
        result["wins"] = task.wins if task else 0
        result["last_error"] = task.last_error if task else ""
        # 自动调度跳过不刷屏；手动执行必须给出可见结果
        if force and task:
            emit(level, f"任务「{task.name}」未执行：{message}", provider=task.provider,
                 task_id=task_id, data={"status": status, "kind": kind, "detail": detail or {}})
        return result

    try:
        task = db.query(Task).filter(Task.id == task_id).first()
        if not task:
            result.update(status="skipped:missing", kind="missing", message="任务不存在或已被删除")
            if force:
                emit("warning", f"任务 #{task_id} 不存在或已被删除", task_id=task_id)
            return result
        if not force and (not task.enabled or task.status == "paused"):
            return _skip("skipped:disabled", "任务已停用/暂停。点「启用」后重试，或直接点「执行」强制运行一次")
        if _is_tripped(db):
            state = db.query(BreakerState).first()
            reason = (state.reason if state else "") or "全局熔断已触发"
            return _skip("skipped:breaker", f"全局熔断中：{reason[:160]}", level="warning", kind="breaker")
        # 限流退避 / 随机长休：冷却期内跳过，不消耗 API 调用
        if task.cooldown_until and task.cooldown_until > datetime.now():
            remain = max(0, int((task.cooldown_until - datetime.now()).total_seconds()))
            is_rate_limit = (task.consecutive_rate_limits or 0) > 0
            if is_rate_limit:
                skip_msg = f"限流冷却中，剩余 {remain // 60} 分 {remain % 60} 秒"
                skip_kind = "cooldown"
            else:
                skip_msg = f"随机长休中（防风控），剩余 {remain // 60} 分 {remain % 60} 秒"
                skip_kind = "rest"
            return _skip(
                "skipped:cooldown",
                skip_msg,
                level="warning" if is_rate_limit else "info",
                kind=skip_kind,
                detail={"cooldown_until": task.cooldown_until.isoformat(), "remain_sec": remain},
            )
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

        attempt = provider.attempt(task, account, creds)

        task.attempts += 1
        task.last_run = datetime.now()
        kind = getattr(attempt, "kind", "unknown") or "unknown"
        result.update(
            ran=True, kind=kind, message=attempt.message, detail=attempt.detail or {},
            attempts=task.attempts, wins=task.wins,
        )

        if attempt.won:
            task.wins += 1
            task.status = "won"
            task.consecutive_rate_limits = 0
            from .models import Acquisition

            acq = attempt.acquisition or {}
            db.add(Acquisition(
                task_id=task.id,
                provider=task.provider,
                shape=acq.get("shape", ""),
                region=acq.get("region", ""),
                identifier=acq.get("identifier", ""),
                detail=acq.get("detail", {}),
            ))
            notifier_win(task, provider, attempt, account)
            # 抢到后自动停用该任务，防止重复创建
            task.enabled = False
            result["status"] = "won"
            result["wins"] = task.wins
            result["detail"] = {**result["detail"], **(acq.get("detail") or {}), "shape": acq.get("shape", "")}
            emit("success", f"任务「{task.name}」抢到目标，已自动停用", provider=task.provider, task_id=task.id)

        elif kind == "rate_limit":
            # 命中 429：指数退避冷却，本轮不再尝试其他配置
            task.consecutive_rate_limits += 1
            base = getattr(attempt, "cooldown_sec", 0) or _setting_int(db, "rate_limit_base_sec", 900)
            cap = _setting_int(db, "rate_limit_max_sec", 14400)
            # 连续限流时冷却翻倍（默认 15m → 30m → 60m → 封顶 4h），base/cap 可配
            factor = 2 ** min(task.consecutive_rate_limits - 1, 3)
            cooldown = min(base * factor, cap)
            task.cooldown_until = datetime.now() + timedelta(seconds=cooldown)
            task.status = "idle"
            task.last_error = f"API 限流，冷却 {cooldown // 60} 分钟"
            result.update(status="rate_limit", message=task.last_error,
                          detail={**result["detail"], "cooldown_until": task.cooldown_until.isoformat(), "cooldown_sec": cooldown})
            emit("danger", f"任务「{task.name}」被限流（第 {task.consecutive_rate_limits} 次），冷却 {cooldown // 60} 分钟",
                 provider=task.provider, task_id=task.id)

        elif kind == "fatal":
            # 认证/参数错误：对所有规格都一样，立即停用任务
            task.errors += 1
            task.status = "error"
            task.enabled = False
            task.last_error = attempt.message[:300]
            result.update(status="fatal", message=task.last_error)
            emit("danger", f"任务「{task.name}」致命错误已停用：{attempt.message[:120]}",
                 provider=task.provider, task_id=task.id)

        elif kind == "quota":
            # 配额限制：只针对当前规格，不惩罚任务，快速跳过
            task.errors += 1
            task.status = "idle"
            task.last_error = f"配额限制（可换更小规格）：{attempt.message[:200]}"
            result.update(status="quota", message=task.last_error)
            emit("warning", f"任务「{task.name}」配额超限，建议换更小规格：{attempt.message[:100]}",
                 provider=task.provider, task_id=task.id)

        elif attempt.in_stock:
            task.status = "idle"
            task.consecutive_rate_limits = 0
            result.update(status="in_stock")
            emit("warning", f"任务「{task.name}」检测到有货：{attempt.message}", provider=task.provider, task_id=task.id)
            notifier_stock(task, attempt)

        elif attempt.ok:
            # capacity / unknown：正常无货，重置限流计数
            task.status = "idle"
            task.last_error = ""
            task.consecutive_rate_limits = 0
            result.update(status="no_stock", message=attempt.message or "当前无可用容量")
            if task.provider != "oracle":
                _set_stock_state(task.id, in_stock=False)
            # 手动执行也要在事件日志留痕；自动轮询的无货不刷屏
            if force:
                emit("info", f"任务「{task.name}」手动执行：{result['message']}",
                     provider=task.provider, task_id=task.id,
                     data={"status": "no_stock", "detail": result["detail"]})
            elif task.provider == "oracle":
                # 实现 rest_probability：按概率进入随机长休（默认约 10 分钟，8~12 分钟），打散抢机节奏
                try:
                    rest_prob = float((task.config or {}).get("rest_probability") or 0)
                except (TypeError, ValueError):
                    rest_prob = 0.0
                if 0 < rest_prob <= 1 and random.random() < rest_prob:
                    try:
                        rest_minutes = max(1, int((task.config or {}).get("rest_minutes") or 10))
                    except (TypeError, ValueError):
                        rest_minutes = 10
                    base_sec = rest_minutes * 60
                    rest_sec = random.randint(max(60, int(base_sec * 0.8)), max(60, int(base_sec * 1.2)))
                    task.cooldown_until = datetime.now() + timedelta(seconds=rest_sec)
                    emit("info", f"任务「{task.name}」触发随机长休，休息 {rest_sec // 60} 分钟",
                         provider=task.provider, task_id=task.id)
        else:
            task.errors += 1
            task.status = "error"
            task.last_error = attempt.message[:300]
            result.update(status="error", message=task.last_error)
            emit("warning", f"任务「{task.name}」失败：{attempt.message[:120]}", provider=task.provider, task_id=task.id)

        result["last_error"] = task.last_error
        db.commit()
    except Exception as exc:  # noqa: BLE001
        msg = f"任务 {task_id} 执行异常：{str(exc)[:200]}"
        result.update(ran=True, status="error", kind="exception", message=msg)
        emit("danger", msg, task_id=task_id)
        try:
            task = db.query(Task).filter(Task.id == task_id).first()
            if task:
                task.status = "error"
                task.last_error = str(exc)[:300]
                result["last_error"] = task.last_error
                result["attempts"] = task.attempts
                result["wins"] = task.wins
                db.commit()
        except Exception:  # noqa: BLE001
            pass
    finally:
        db.close()
        # 执行历史落库：无论成功/失败/跳过都记一条，供任务页查看历史
        try:
            elapsed = int((_time.monotonic() - _started) * 1000)
            detail = result.get("detail") or {}
            try:
                import json
                detail = json.loads(json.dumps(detail, default=str))
            except Exception:  # noqa: BLE001
                detail = {"raw": str(detail)[:1000]}
            rec_db = SessionLocal()
            try:
                rec_db.add(TaskRun(
                    task_id=task_id,
                    trigger="manual" if force else "auto",
                    status=result.get("status", "skipped"),
                    kind=result.get("kind", ""),
                    message=str(result.get("message") or "")[:1000],
                    detail=detail,
                    elapsed_ms=elapsed,
                    ran=bool(result.get("ran")),
                ))
                rec_db.commit()
            finally:
                rec_db.close()
        except Exception:  # noqa: BLE001 历史写入失败不能影响抢机主流程
            pass
    return result


def _get_stock_state(task_id: int) -> dict:
    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == f"stock_state:{task_id}").first()
        if row and isinstance(row.value, dict):
            return {"in_stock": bool(row.value.get("in_stock")), "last_notified_at": float(row.value.get("last_notified_at") or 0.0)}
        return {"in_stock": False, "last_notified_at": 0.0}
    finally:
        db.close()


def _set_stock_state(task_id: int, *, in_stock: bool, last_notified_at: float | None = None) -> None:
    key = f"stock_state:{task_id}"
    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == key).first()
        prev_ts = 0.0
        if row and isinstance(row.value, dict):
            try:
                prev_ts = float(row.value.get("last_notified_at") or 0.0)
            except (TypeError, ValueError):
                prev_ts = 0.0
        payload = {"in_stock": in_stock, "last_notified_at": last_notified_at if last_notified_at is not None else prev_ts}
        if row is None:
            db.add(Setting(key=key, value=payload))
        else:
            row.value = payload
        db.commit()
    finally:
        db.close()


def notifier_win(task: Task, provider, result, account) -> None:
    from . import notifier

    detail = result.detail or {}
    action_url = detail.get("invoice_url") or detail.get("cart_url") or detail.get("action_url") or ""
    body = f"Provider：{provider.label}\n详情：{result.message}\n时间：{datetime.now()}"
    if action_url:
        body += f"\n链接：{action_url}"
    notifier.notify(
        f"抢到了！{task.name}",
        body,
        url=action_url,
        meta={"task_id": task.id, "provider": task.provider, "event": "won"},
    )


def notifier_stock(task: Task, result) -> None:
    """补货有货通知：默认边沿触发（缺货→有货立即推送），兼容固定冷却模式。

    edge 模式：
      - 当上一次状态为缺货，本次转为有货时立即推送（仅保留 60 秒防抖），
        避免错过同一天的第二轮补货。
      - 若持续有货，则回退到 cooldown_sec（默认 86400 秒）防止刷屏。
    cooldown 模式：
      - 始终按 cooldown_sec 冷却。
    """
    from . import notifier

    cfg = task.config or {}
    notify_mode = str(cfg.get("notify_mode") or "edge").lower()
    cooldown = int(cfg.get("cooldown_sec", 86400) or 0)
    state = _get_stock_state(task.id)
    now_ts = time.time()
    was_in_stock = state["in_stock"]
    last = state["last_notified_at"]

    # 兼容旧键 stock_notify_at:{task.id}
    if last <= 0.0:
        db = SessionLocal()
        try:
            row = db.query(Setting).filter(Setting.key == f"stock_notify_at:{task.id}").first()
            if row and row.value:
                val = row.value.get("value") if isinstance(row.value, dict) else row.value
                try:
                    last = float(val)
                except (TypeError, ValueError):
                    last = 0.0
        finally:
            db.close()

    if notify_mode == "edge" and not was_in_stock:
        # 边沿触发：仅 60 秒防抖，避免短时抖动重复推
        effective_cooldown = 60
    else:
        effective_cooldown = cooldown

    remain = effective_cooldown - (now_ts - last)
    if effective_cooldown > 0 and remain > 0:
        _set_stock_state(task.id, in_stock=True, last_notified_at=last)
        emit("info", f"任务「{task.name}」有货通知冷却中，{int(remain)} 秒后才会再次提醒",
             provider=task.provider, task_id=task.id)
        return

    _set_stock_state(task.id, in_stock=True, last_notified_at=now_ts)
    detail = result.detail or {}
    action_url = detail.get("action_url") or detail.get("final_url") or cfg.get("url") or ""
    body = f"{result.message}\n时间：{datetime.now()}"
    if action_url:
        body += f"\n直达链接：{action_url}"
    notifier.notify(
        f"有货提醒：{task.name}",
        body,
        url=action_url,
        meta={"task_id": task.id, "provider": task.provider, "event": "in_stock"},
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
        over_accounts = []
        creds_map: dict[int, dict] = {}
        for acc in accounts:
            creds = decrypt_json(acc.credentials)
            creds_map[acc.id] = creds
            try:
                compartment = creds.get("compartment_ocid") or creds.get("tenancy_ocid")
                cost, over = op.check_budget(creds, compartment, limit)
                max_cost = max(max_cost, cost)
                if over:
                    over_accounts.append((acc, f"账号 {acc.name} 本月费用 ${cost:.2f} 超过预算 ${limit:.2f}"))
            except Exception as exc:  # noqa: BLE001
                emit("warning", f"预算核对异常 {acc.name}：{str(exc)[:150]}", provider="oracle")

        if over_accounts:
            reason = "；".join(r for _, r in over_accounts)
            emit("danger", f"预算超支：{reason}", provider="oracle")
            # 方案 B：区分处理（付费机按开关停、ARM 停最新、AMD 保留），不锁死全局熔断
            breaker.trip_budget(reason, [acc for acc, _ in over_accounts], creds_map)
        if state:
            state.monthly_cost = max_cost
            state.last_budget_check = datetime.now()
            db.commit()
    finally:
        db.close()


def reschedule_mail_job() -> None:
    """按面板当前配置重排邮箱检查周期（保存设置时调用，改动立即生效）。"""
    if _scheduler is None:
        return
    interval = mailwatch.get_mail_interval()
    try:
        # APScheduler 3.11 签名：reschedule_job(job_id, jobstore=None, trigger=None, **trigger_args)
        # 第二个位置参数是 jobstore，不是 trigger；必须用关键字传 trigger，否则
        # trigger 回退为 None → date 触发器，seconds 传给 DateTrigger 会报错。
        # 不要传 next_run_time：它会被当作 trigger_args 传给 IntervalTrigger 而报错；
        # reschedule_job 内部已按新 trigger 从当前时刻自动计算下次触发时间。
        _scheduler.reschedule_job(MAIL_JOB, trigger="interval", seconds=interval)
        emit("info", f"邮箱检查周期已更新为 {interval} 秒", provider="mailwatch")
    except Exception as exc:  # noqa: BLE001
        emit("warning", f"邮箱周期更新失败：{str(exc)[:120]}", provider="mailwatch")


def check_mail_job() -> None:
    # 自检：面板改了周期但 reschedule 未触发时，这里兜底对齐
    if _scheduler is not None:
        job = _scheduler.get_job(MAIL_JOB)
        want = mailwatch.get_mail_interval()
        if job is not None:
            try:
                cur = int(job.trigger.interval.total_seconds())
            except Exception:  # noqa: BLE001
                cur = -1
            if cur != want:
                reschedule_mail_job()
    db = SessionLocal()
    try:
        if _is_tripped(db):
            return
    finally:
        db.close()
    mailwatch.check_mail()


def reschedule_cloud_job() -> None:
    """按面板配置重排云状态缓存刷新周期（保存间隔时调用）。"""
    if _scheduler is None:
        return
    from . import cloudstate

    db = SessionLocal()
    try:
        interval = cloudstate.get_interval(db)
    finally:
        db.close()
    try:
        # trigger 必须用关键字传，详见 reschedule_mail_job 注释（APScheduler 3.11 签名）
        _scheduler.reschedule_job(CLOUD_JOB, trigger="interval", seconds=interval)
        emit("info", f"云状态刷新周期已更新为 {interval} 秒", provider="system")
    except Exception as exc:  # noqa: BLE001
        emit("warning", f"云状态刷新周期更新失败：{str(exc)[:120]}", provider="system")


def refresh_cloud_job() -> None:
    """后台刷新实例 + 流量缓存（每小时，由 CLOUD_JOB 调度）。"""
    from . import cloudstate

    # 自检周期对齐（面板改了但 reschedule 未触发时兜底）
    if _scheduler is not None:
        job = _scheduler.get_job(CLOUD_JOB)
        if job is not None:
            db = SessionLocal()
            try:
                want = cloudstate.get_interval(db)
            finally:
                db.close()
            try:
                cur = int(job.trigger.interval.total_seconds())
            except Exception:  # noqa: BLE001
                cur = -1
            if cur != want:
                reschedule_cloud_job()
    cloudstate.refresh_cache()


def cleanup_old_records_job() -> None:
    """每日清理 30 天前的历史执行记录与事件日志，防止 SQLite 体积无限膨胀。"""
    from .models import Event

    cutoff = datetime.now() - timedelta(days=30)
    db = SessionLocal()
    try:
        runs_deleted = db.query(TaskRun).filter(TaskRun.ts < cutoff).delete(synchronize_session=False)
        events_deleted = db.query(Event).filter(Event.ts < cutoff).delete(synchronize_session=False)
        db.commit()
        if runs_deleted or events_deleted:
            emit("info", f"定期清理完成：移除 {runs_deleted} 条历史执行记录、{events_deleted} 条旧事件", provider="system")
    except Exception as exc:  # noqa: BLE001
        emit("warning", f"定期清理失败：{str(exc)[:150]}", provider="system")
    finally:
        db.close()


def sync_jobs() -> None:
    """根据数据库中任务配置，增删调度器 job。"""
    if _scheduler is None:
        return
    db = SessionLocal()
    try:
        desired = {JOB_PREFIX + str(t.id): t for t in db.query(Task).all()}
        current = {j.id for j in _scheduler.get_jobs()}
        for job_id in list(current):
            if job_id.startswith(JOB_PREFIX) and job_id not in desired:
                _scheduler.remove_job(job_id)
                _job_base_intervals.pop(job_id, None)
        for job_id, task in desired.items():
            # 已停用任务从调度器移除，避免无意义空转写入 skipped:disabled 记录
            if not task.enabled:
                if job_id in current:
                    _scheduler.remove_job(job_id)
                _job_base_intervals.pop(job_id, None)
                continue
            # Oracle 任务间隔下限 120 秒（社区实测安全下限），并叠加随机抖动
            base_interval = max(5, task.interval_sec or 60)
            if task.provider == "oracle":
                base_interval = max(120, base_interval)
                jitter = min(300, int((task.config or {}).get("jitter_sec", 30) or 0))
                interval = base_interval + random.randint(0, jitter)
            else:
                interval = base_interval
            if job_id in current:
                # 仅在基础间隔发生变化时才重排，避免增删改其他任务时重置无关任务的计时
                if _job_base_intervals.get(job_id) != base_interval:
                    _scheduler.reschedule_job(job_id, trigger="interval", seconds=interval)
                    _job_base_intervals[job_id] = base_interval
            else:
                _scheduler.add_job(
                    run_task_once,
                    trigger="interval",
                    seconds=interval,
                    args=[task.id],
                    id=job_id,
                    replace_existing=True,
                    next_run_time=datetime.now(),
                )
                _job_base_intervals[job_id] = base_interval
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
    # 邮箱探测延迟 90 秒再首跑：容器刚启动就登录最容易撞上 163 的限流窗口
    _scheduler.add_job(
        check_mail_job, "interval", seconds=mailwatch.get_mail_interval(), id=MAIL_JOB,
        next_run_time=datetime.now() + timedelta(seconds=90),
    )
    # 云状态缓存（实例+流量）：启动 30 秒后首刷一次，之后每小时（可配）
    from . import cloudstate

    _cdb = SessionLocal()
    try:
        cloud_interval = cloudstate.get_interval(_cdb)
    finally:
        _cdb.close()
    _scheduler.add_job(
        refresh_cloud_job, "interval", seconds=cloud_interval, id=CLOUD_JOB,
        next_run_time=datetime.now() + timedelta(seconds=30),
    )
    # 历史记录清理：每天执行一次，保留最近 30 天
    _scheduler.add_job(
        cleanup_old_records_job, "interval", seconds=86400, id=CLEANUP_JOB,
        next_run_time=datetime.now() + timedelta(minutes=10),
    )
    # 外部情报 RSS 轮询：每 3 分钟检查一次（未配置订阅时零开销跳过）
    from . import intel

    _scheduler.add_job(
        intel.check_rss_feeds, "interval", seconds=180, id=INTEL_JOB,
        next_run_time=datetime.now() + timedelta(seconds=60),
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
