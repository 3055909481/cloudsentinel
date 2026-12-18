"""事件流 API：历史查询 + SSE 实时推送 + 抢到记录。"""
from __future__ import annotations

import asyncio
from typing import AsyncGenerator

from fastapi import APIRouter, Depends, Query, Request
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
