"""外部情报 Webhook API：供 TG 补货频道监控脚本 / NodeSeek 爬虫等秒级唤醒任务。"""
from __future__ import annotations

import secrets

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from .. import auth, intel, notifier
from ..database import SessionLocal
from ..events import emit
from ..models import Setting

router = APIRouter(prefix="/api/hooks", tags=["hooks"])


class RestockHookIn(BaseModel):
    provider: str = ""
    title: str = ""
    url: str = ""
    keywords: list[str] = Field(default_factory=list)
    task_id: int | None = None
    direct_notify: bool = False


def _get_hook_token() -> str:
    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == "intel_hook_token").first()
        if not row or not row.value:
            return ""
        val = row.value.get("value") if isinstance(row.value, dict) else row.value
        return str(val or "").strip()
    finally:
        db.close()


def _verify_hook_auth(request: Request) -> None:
    expected = _get_hook_token()
    provided = (request.headers.get("X-Hook-Token") or request.query_params.get("token") or "").strip()
    if expected and provided and secrets.compare_digest(provided, expected):
        return
    auth_header = request.headers.get("Authorization") or ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header.split(" ", 1)[1].strip()
        if token:
            auth.decode_token(token)
            return
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Webhook 鉴权失败")


@router.post("/restock")
def restock_hook(payload: RestockHookIn, request: Request):
    """接收外部补货情报并立即唤醒匹配任务。"""
    _verify_hook_auth(request)
    text = " ".join([payload.title, payload.url, " ".join(payload.keywords)]).strip()
    triggered = intel.match_and_trigger_tasks(
        provider=payload.provider.strip(),
        text=text,
        task_id=payload.task_id,
    )
    emit(
        "warning",
        f"收到补货情报 Webhook：{payload.title or payload.provider or '未知'}（唤醒 {len(triggered)} 个任务）",
        provider="intel",
        data={"url": payload.url, "triggered_task_ids": triggered, "provider": payload.provider},
    )
    if payload.direct_notify:
        notifier.notify(
            f"补货情报：{payload.title or payload.provider or '新补货'}",
            f"平台：{payload.provider or '通用'}\n唤醒任务：{triggered or '无'}\n链接：{payload.url}",
            url=payload.url,
            meta={"source": "webhook", "triggered": triggered},
        )
    return {"ok": True, "triggered_task_ids": triggered}
