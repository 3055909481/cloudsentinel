"""外部情报触发器：RSS / Atom 订阅轮询 + Webhook 补货信号联动。

检测到补货情报后：
  1) 立即唤醒匹配的抢购任务（跳过等待间隔）；
  2) 可选直接通过多渠道通知推送直达链接。
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from typing import Any

import httpx

from . import notifier
from .database import SessionLocal
from .events import emit
from .models import Setting, Task


def _strip_ns(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def parse_feed(xml_text: str) -> list[dict[str, str]]:
    """解析 RSS 2.0 或 Atom XML，返回标准化的条目列表。"""
    if not xml_text or not xml_text.strip():
        return []
    root = ET.fromstring(xml_text)
    entries: list[dict[str, str]] = []
    for elem in root.iter():
        name = _strip_ns(elem.tag).lower()
        if name not in ("item", "entry"):
            continue
        title = link = entry_id = summary = ""
        for child in elem:
            cname = _strip_ns(child.tag).lower()
            text = (child.text or "").strip()
            if cname == "title":
                title = text
            elif cname == "link":
                link = text or (child.attrib.get("href") or "").strip()
            elif cname in ("guid", "id"):
                entry_id = text
            elif cname in ("description", "summary", "content"):
                summary = text
        uid = entry_id or link or title
        if uid:
            entries.append({"id": uid, "title": title, "link": link, "summary": summary[:500]})
    return entries


def _task_matches(task: Task, provider: str, text_low: str) -> bool:
    if provider and task.provider != provider:
        return False
    if not text_low:
        return bool(provider)
    cfg = task.config or {}
    haystacks = [task.name or "", str(cfg.get("plan") or ""), str(cfg.get("url") or "")]
    for h in haystacks:
        hl = h.strip().lower()
        if hl and hl in text_low:
            return True
    # 若仅按 provider 命中且关键词包含 provider 名称也放行
    if provider and provider.lower() in text_low:
        return True
    return False


def match_and_trigger_tasks(
    *,
    provider: str = "",
    text: str = "",
    task_id: int | None = None,
) -> list[int]:
    """根据情报匹配已启用的任务并立即触发执行，返回被唤醒的 task_id 列表。"""
    from . import engine

    db = SessionLocal()
    try:
        if task_id is not None:
            t = db.query(Task).filter(Task.id == task_id, Task.enabled.is_(True)).first()
            targets = [t] if t else []
        else:
            q = db.query(Task).filter(Task.enabled.is_(True))
            if provider:
                q = q.filter(Task.provider == provider)
            candidates = q.all()
            text_low = (text or "").lower()
            targets = [t for t in candidates if _task_matches(t, provider, text_low)]
        ids = [t.id for t in targets]
    finally:
        db.close()

    for tid in ids:
        try:
            engine.trigger_now(tid)
        except Exception as exc:  # noqa: BLE001
            emit("warning", f"情报触发任务 #{tid} 失败：{str(exc)[:120]}", provider="intel", task_id=tid)
    return ids


def _get_setting_val(db, key: str, default: Any):
    row = db.query(Setting).filter(Setting.key == key).first()
    if not row or row.value is None:
        return default
    val = row.value
    if isinstance(val, dict) and "value" in val:
        return val["value"]
    return val


def check_rss_feeds() -> dict[str, Any]:
    """轮询 Setting('intel_rss_feeds') 中启用的 RSS/Atom 订阅。"""
    db = SessionLocal()
    try:
        feeds = _get_setting_val(db, "intel_rss_feeds", [])
        if not isinstance(feeds, list) or not feeds:
            return {"ok": True, "checked": 0, "matched": 0, "triggered": []}
        seen_raw = _get_setting_val(db, "intel_rss_seen", [])
        seen = [str(x) for x in seen_raw] if isinstance(seen_raw, list) else []
        seen_set = set(seen)
        first_run = len(seen) == 0
    finally:
        db.close()

    checked = 0
    matched_count = 0
    triggered_all: list[int] = []
    new_seen: list[str] = []

    for feed in feeds:
        if not isinstance(feed, dict) or not feed.get("enabled", True):
            continue
        url = str(feed.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        keywords = feed.get("keywords") or []
        if isinstance(keywords, str):
            keywords = [k.strip() for k in keywords.replace(";", ",").split(",") if k.strip()]
        provider = str(feed.get("provider") or "").strip()
        name = str(feed.get("name") or url).strip()
        direct_notify = bool(feed.get("direct_notify", True))
        checked += 1
        try:
            resp = httpx.get(url, timeout=15, follow_redirects=True)
            if resp.status_code >= 400:
                emit("warning", f"情报 RSS 拉取失败 {name} (HTTP {resp.status_code})", provider="intel")
                continue
            items = parse_feed(resp.text)
        except Exception as exc:  # noqa: BLE001
            emit("warning", f"情报 RSS 异常 {name}：{str(exc)[:140]}", provider="intel")
            continue

        for it in items:
            uid = f"{url}|{it['id']}"
            if uid in seen_set:
                continue
            seen_set.add(uid)
            new_seen.append(uid)
            if first_run:
                continue
            hay = f"{it['title']}\n{it['summary']}".lower()
            if keywords and not any(str(k).lower() in hay for k in keywords):
                continue
            matched_count += 1
            tids = match_and_trigger_tasks(provider=provider, text=f"{it['title']} {it['summary']}")
            triggered_all.extend(tids)
            emit(
                "warning",
                f"情报命中 [{name}]：{it['title']}（唤醒 {len(tids)} 个任务）",
                provider="intel",
                data={"url": it["link"], "triggered": tids},
            )
            if direct_notify:
                notifier.notify(
                    f"补货情报：{it['title']}",
                    f"来源：{name}\n唤醒任务：{tids or '无'}\n链接：{it['link']}",
                    url=it["link"],
                    meta={"source": name, "triggered": tids},
                )

    if new_seen:
        merged = (seen + new_seen)[-500:]
        db = SessionLocal()
        try:
            row = db.query(Setting).filter(Setting.key == "intel_rss_seen").first()
            if row is None:
                db.add(Setting(key="intel_rss_seen", value=merged))
            else:
                row.value = merged
            db.commit()
        finally:
            db.close()

    return {"ok": True, "checked": checked, "matched": matched_count, "triggered": triggered_all}
