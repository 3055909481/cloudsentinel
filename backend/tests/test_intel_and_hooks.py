"""外部情报触发器测试：Webhook 鉴权/唤醒与 RSS/Atom 解析去重。"""
from __future__ import annotations

from types import SimpleNamespace

from app import engine as engine_mod, intel
from app.models import Setting, Task

RSS_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Restock</title>
  <item><guid>g1</guid><title>DMIT WEE Restocked</title><link>https://dmit.io/cart?pid=1</link><description>WEE available now</description></item>
</channel></rss>"""

ATOM_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Restock Atom</title>
  <entry><id>a1</id><title>Bandwagon MINIBOX</title><link href="https://bwh81.net/cart?pid=2"/><summary>back in stock</summary></entry>
</feed>"""


def test_parse_rss_and_atom_feeds():
    rss = intel.parse_feed(RSS_SAMPLE)
    assert len(rss) == 1 and rss[0]["id"] == "g1" and rss[0]["link"] == "https://dmit.io/cart?pid=1"
    atom = intel.parse_feed(ATOM_SAMPLE)
    assert len(atom) == 1 and atom[0]["id"] == "a1" and atom[0]["link"] == "https://bwh81.net/cart?pid=2"


def test_restock_webhook_auth_and_trigger(client, auth_headers, temp_db, monkeypatch):
    triggered: list[int] = []
    monkeypatch.setattr(engine_mod, "trigger_now", lambda tid: triggered.append(tid))

    db = temp_db()
    try:
        db.query(Setting).filter(Setting.key == "intel_hook_token").first().value = {"value": "my-hook-secret"}
        t = Task(name="DMIT WEE", provider="dmit", enabled=True, config={"plan": "WEE", "url": "https://dmit.io/cart"})
        db.add(t)
        db.commit()
        db.refresh(t)
        tid = t.id
    finally:
        db.close()

    # 无鉴权 -> 401
    assert client.post("/api/hooks/restock", json={"provider": "dmit", "title": "WEE"}).status_code == 401
    # 错误 token -> 401
    assert client.post("/api/hooks/restock", json={"provider": "dmit"}, headers={"X-Hook-Token": "bad"}).status_code == 401

    # 正确 X-Hook-Token -> 200 并唤醒任务
    resp = client.post(
        "/api/hooks/restock",
        json={"provider": "dmit", "title": "DMIT WEE Restocked", "url": "https://dmit.io/cart"},
        headers={"X-Hook-Token": "my-hook-secret"},
    )
    assert resp.status_code == 200
    assert resp.json()["triggered_task_ids"] == [tid]
    assert triggered == [tid]

    # Bearer JWT 也可用
    triggered.clear()
    resp2 = client.post("/api/hooks/restock", json={"task_id": tid, "title": "manual"}, headers=auth_headers)
    assert resp2.status_code == 200
    assert triggered == [tid]


def test_check_rss_feeds_dedup_and_trigger(temp_db, monkeypatch):
    triggered: list[int] = []
    notified: list[str] = []
    monkeypatch.setattr(engine_mod, "trigger_now", lambda tid: triggered.append(tid))
    monkeypatch.setattr("app.notifier.notify", lambda subj, body, **kw: notified.append(subj) or True)

    db = temp_db()
    try:
        db.add(Task(name="DMIT WEE", provider="dmit", enabled=True, config={"plan": "WEE", "url": "https://dmit.io/cart"}))
        db.query(Setting).filter(Setting.key == "intel_rss_feeds").first().value = [
            {"name": "NS", "url": "https://rss.test/feed", "provider": "dmit", "keywords": ["WEE"], "enabled": True}
        ]
        db.commit()
    finally:
        db.close()

    # 第 1 次建立基线不触发
    monkeypatch.setattr(intel.httpx, "get", lambda *a, **kw: SimpleNamespace(status_code=200, text=RSS_SAMPLE))
    r1 = intel.check_rss_feeds()
    assert r1["matched"] == 0 and triggered == []

    # 第 2 次出现新条目标识 g2 -> 触发任务并通知
    new_xml = RSS_SAMPLE.replace("<guid>g1</guid>", "<guid>g2</guid>")
    monkeypatch.setattr(intel.httpx, "get", lambda *a, **kw: SimpleNamespace(status_code=200, text=new_xml))
    r2 = intel.check_rss_feeds()
    assert r2["matched"] == 1 and len(triggered) == 1 and len(notified) == 1

    # 第 3 次相同 g2 -> 去重不重复触发
    r3 = intel.check_rss_feeds()
    assert r3["matched"] == 0 and len(triggered) == 1
