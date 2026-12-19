"""事件总线：写库 + 内存广播（SSE）。

所有模块通过 emit() 记录事件，前端通过 /api/events/stream 实时接收。
"""
from __future__ import annotations

import asyncio
import json
from collections import deque
from typing import Any

from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import Event


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()
        self._lock = asyncio.Lock()
        self._buffer: deque[dict[str, Any]] = deque(maxlen=200)
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """保存 FastAPI 主事件循环，供后台同步线程安全投递 SSE 广播。"""
        self._loop = loop

    async def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        async with self._lock:
            self._subscribers.add(q)
            for item in list(self._buffer)[-20:]:
                q.put_nowait(item)
        return q

    async def unsubscribe(self, q: asyncio.Queue) -> None:
        async with self._lock:
            self._subscribers.discard(q)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        self._buffer.append(payload)
        async with self._lock:
            dead = []
            for q in self._subscribers:
                try:
                    q.put_nowait(payload)
                except asyncio.QueueFull:
                    dead.append(q)
            for q in dead:
                self._subscribers.discard(q)

    def emit(
        self,
        level: str,
        message: str,
        *,
        provider: str = "",
        task_id: int | None = None,
        data: dict[str, Any] | None = None,
        db: Session | None = None,
    ) -> None:
        """同步落库，随后由调用方决定是否在事件循环里广播。

        为避免在同步 Provider 线程里访问事件循环，broadcast 通过
        schedule_broadcast() 投递到主循环。
        """
        own_db = db is None
        session = db or SessionLocal()
        try:
            ev = Event(
                level=level,
                message=message,
                provider=provider,
                task_id=task_id,
                data=data or {},
            )
            session.add(ev)
            session.commit()
            session.refresh(ev)
            payload = {
                "id": ev.id,
                "ts": ev.ts.isoformat(),
                "level": ev.level,
                "provider": ev.provider,
                "task_id": ev.task_id,
                "message": ev.message,
                "data": ev.data,
            }
        finally:
            if own_db:
                session.close()

        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.broadcast(payload))
        except RuntimeError:
            # 后台同步线程：通过主事件循环线程安全地广播给所有 SSE 订阅者
            if self._loop is not None and self._loop.is_running():
                try:
                    self._loop.call_soon_threadsafe(
                        lambda p=payload: self._loop.create_task(self.broadcast(p))
                    )
                except RuntimeError:
                    self._buffer.append(payload)
            else:
                self._buffer.append(payload)

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        return list(self._buffer)[-limit:]

    def clear_buffer(self) -> None:
        """清空内存广播缓冲（配合清空事件日志，避免 SSE 旧事件回流）。"""
        try:
            self._buffer.clear()
        except Exception:  # noqa: BLE001
            pass

    def sse_format(self, payload: dict[str, Any]) -> str:
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


bus = EventBus()


def emit(level: str, message: str, **kwargs: Any) -> None:
    bus.emit(level, message, **kwargs)
