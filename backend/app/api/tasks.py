"""任务管理 API。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import engine
from ..database import get_db
from ..events import emit
from ..models import Task, TaskRun
from ..providers import get_provider
from ..schemas import TaskIn, TaskOut, TaskUpdate

router = APIRouter(prefix="/api/tasks", tags=["tasks"])


@router.get("", response_model=list[TaskOut])
def list_tasks(db: Session = Depends(get_db)):
    return db.query(Task).order_by(Task.id).all()


@router.post("", response_model=TaskOut)
def create_task(payload: TaskIn, db: Session = Depends(get_db)):
    try:
        provider = get_provider(payload.provider)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    ok, err = provider.validate(payload.config)
    if not ok:
        raise HTTPException(400, err)
    row = Task(
        name=payload.name,
        provider=payload.provider,
        account_id=payload.account_id,
        enabled=payload.enabled,
        config=payload.config,
        interval_sec=payload.interval_sec or provider.default_interval,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    engine.sync_jobs()
    emit("info", f"创建任务「{row.name}」", provider=row.provider, task_id=row.id)
    return row


@router.put("/{task_id}", response_model=TaskOut)
def update_task(task_id: int, payload: TaskUpdate, db: Session = Depends(get_db)):
    row = db.query(Task).filter(Task.id == task_id).first()
    if not row:
        raise HTTPException(404, "任务不存在")
    data = payload.model_dump(exclude_unset=True)
    if "config" in data and data["config"] is not None:
        ok, err = get_provider(row.provider).validate(data["config"])
        if not ok:
            raise HTTPException(400, err)
    for k, v in data.items():
        setattr(row, k, v)
    db.commit()
    db.refresh(row)
    engine.sync_jobs()
    return row


@router.delete("/{task_id}")
def delete_task(task_id: int, db: Session = Depends(get_db)):
    row = db.query(Task).filter(Task.id == task_id).first()
    if not row:
        raise HTTPException(404, "任务不存在")
    db.delete(row)
    db.commit()
    engine.sync_jobs()
    return {"ok": True}


@router.post("/{task_id}/toggle", response_model=TaskOut)
def toggle_task(task_id: int, db: Session = Depends(get_db)):
    row = db.query(Task).filter(Task.id == task_id).first()
    if not row:
        raise HTTPException(404, "任务不存在")
    row.enabled = not row.enabled
    if row.enabled:
        row.status = "idle"
        row.last_error = ""
    else:
        row.status = "paused"
    db.commit()
    db.refresh(row)
    engine.sync_jobs()
    emit("info", f"任务「{row.name}」{'已启用' if row.enabled else '已暂停'}", provider=row.provider, task_id=row.id)
    return row


@router.post("/{task_id}/run")
def run_task(task_id: int, db: Session = Depends(get_db)):
    """手动执行：同步跑完一次并返回结构化结果，让面板能直接展示结果与原因。"""
    row = db.query(Task).filter(Task.id == task_id).first()
    if not row:
        raise HTTPException(404, "任务不存在")
    # 立即释放 API 侧会话，避免在 provider 执行期间长时间持有连接
    db.close()
    result = engine.run_task_once(task_id, force=True)
    return {"ok": True, **result}


@router.get("/{task_id}/runs")
def task_runs(task_id: int, limit: int = 100, db: Session = Depends(get_db)):
    """返回单个任务的执行历史（最新在前）。"""
    rows = (db.query(TaskRun)
            .filter(TaskRun.task_id == task_id)
            .order_by(TaskRun.id.desc())
            .limit(min(limit, 500))
            .all())
    return [{
        "id": r.id, "ts": r.ts.isoformat(), "trigger": r.trigger,
        "status": r.status, "kind": r.kind, "message": r.message,
        "detail": r.detail or {}, "elapsed_ms": r.elapsed_ms, "ran": r.ran,
    } for r in rows]


@router.delete("/{task_id}/runs")
def clear_task_runs(task_id: int, db: Session = Depends(get_db)):
    """清空单个任务的执行历史。"""
    deleted = db.query(TaskRun).filter(TaskRun.task_id == task_id).delete(synchronize_session=False)
    db.commit()
    return {"ok": True, "deleted": deleted}


@router.post("/{task_id}/clear-cooldown")
def clear_cooldown(task_id: int, db: Session = Depends(get_db)):
    """人工解除限流冷却（确认风控已解除后使用）。"""
    row = db.query(Task).filter(Task.id == task_id).first()
    if not row:
        raise HTTPException(404, "任务不存在")
    row.cooldown_until = None
    row.consecutive_rate_limits = 0
    db.commit()
    emit("info", f"任务「{row.name}」限流冷却已人工解除", provider=row.provider, task_id=task_id)
    return {"ok": True}
