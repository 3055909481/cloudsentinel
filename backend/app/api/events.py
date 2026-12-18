"""事件流 API：历史查询 + SSE 实时推送 + 抢到记录。"""
from __future__ import annotations

import asyncio
from typing import AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from ..database import get_db
from ..events import bus
from ..models import Acquisition, Event
from ..schemas import AcquisitionOut, EventOut

router = APIRouter(prefix="/api/events", tags=["events"])


@router.get("", response_model=list[EventOut])
def list_events(limit: int = Query(50, le=500), level: str | None = None, db: Session = Depends(get_db)):
    q = db.query(Event)
    if level:
        q = q.filter(Event.level == level)
    return q.order_by(Event.id.desc()).limit(limit).all()


@router.delete("")
def clear_events(
    level: str | None = None,
    before_id: int | None = None,
    db: Session = Depends(get_db),
):
    """清空事件日志。

    - 不带参数：清空全部
    - level=info：只清指定等级
    - before_id=N：只清 id <= N 的旧事件（保留最新的）
    抢到记录（acquisitions）不受影响。
    """
    q = db.query(Event)
    if level:
        q = q.filter(Event.level == level)
    if before_id is not None:
        q = q.filter(Event.id <= before_id)
    deleted = q.delete(synchronize_session=False)
    db.commit()
    # 同步清掉内存广播缓冲，避免 SSE 重连时旧事件回流
    bus.clear_buffer()
    return {"ok": True, "deleted": deleted}


@router.get("/acquisitions", response_model=list[AcquisitionOut])
def list_acquisitions(limit: int = Query(50, le=500), db: Session = Depends(get_db)):
    return db.query(Acquisition).order_by(Acquisition.id.desc()).limit(limit).all()


@router.get("/stream")
async def stream(request: Request) -> StreamingResponse:
    async def gen() -> AsyncGenerator[str, None]:
        q = await bus.subscribe()
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=15)
                    yield bus.sse_format(payload)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            await bus.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
    })
