"""多渠道通知、调度器 sync_jobs、边沿触发通知、长休概率与跨线程 SSE 广播测试。"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from app import engine as engine_mod, events, notifier
from app.models import Setting, Task
from app.providers.base import AttemptResult


def test_multichannel_notify_telegram_bark_webhook(temp_db, monkeypatch):
    db = temp_db()
    try:
        db.query(Setting).filter(Setting.key == "notify_channels").first().value = {
            "telegram": {"enabled": True, "bot_token": "TG123", "chat_id": "99", "api_base": "https://tg.test"},
            "bark": {"enabled": True, "url": "https://bark.test/KEY", "sound": "alarm", "group": "CS"},
            "webhook": {"enabled": True, "url": "https://hook.test", "secret": "sec", "type": "generic"},
        }
        db.commit()
    finally:
        db.close()

    calls: list[tuple[str, dict, dict]] = []

    def fake_post(url, json=None, content=None, headers=None, timeout=15):
        payload = json if json is not None else __import__("json").loads(content.decode("utf-8"))
        calls.append((url, payload, headers or {}))
        return SimpleNamespace(status_code=200, text='{"ok":true}', json=lambda: {"ok": True})

    monkeypatch.setattr(notifier.httpx, "post", fake_post)
    ok = notifier.notify("有货提醒", "DMIT WEE 有货", url="https://dmit.io/cart")
    assert ok is True
    assert len(calls) == 3

    tg_url, tg_body, _ = calls[0]
    assert tg_url == "https://tg.test/botTG123/sendMessage"
    assert tg_body["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://dmit.io/cart"

    bark_url, bark_body, _ = calls[1]
    assert bark_url == "https://bark.test/KEY"
    assert bark_body["url"] == "https://dmit.io/cart"

    wh_url, wh_body, wh_headers = calls[2]
    assert wh_url == "https://hook.test"
    assert wh_body["url"] == "https://dmit.io/cart"
    assert wh_headers["X-Signature-256"].startswith("sha256=")


def test_edge_triggered_stock_notifications(temp_db, monkeypatch):
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr("app.notifier.notify", lambda subj, body, **kw: sent.append((subj, kw.get("url", ""))) or True)

    task = SimpleNamespace(id=42, name="DMIT WEE", provider="dmit", config={"notify_mode": "edge", "cooldown_sec": 86400, "url": "https://dmit.io/cart"})
    res = AttemptResult(ok=True, in_stock=True, message="in stock", detail={"action_url": "https://dmit.io/cart?promocode=TEST"})

    # 首次 False -> True：立即推送
    engine_mod.notifier_stock(task, res)
    assert len(sent) == 1
    assert sent[0][1] == "https://dmit.io/cart?promocode=TEST"

    # 持续有货 True -> True：受 86400s 冷却抑制
    engine_mod.notifier_stock(task, res)
    assert len(sent) == 1

    # 变为无货后重置状态（模拟上次发送已超过 60s）
    engine_mod._set_stock_state(42, in_stock=False, last_notified_at=0.0)
    engine_mod.notifier_stock(task, res)
    assert len(sent) == 2


def test_sync_jobs_removes_disabled_and_keeps_untouched(temp_db, monkeypatch):
    db = temp_db()
    try:
        t1 = Task(name="enabled-1", provider="whmcs", enabled=True, interval_sec=120, config={"url": "https://a.com"})
        t2 = Task(name="disabled-2", provider="whmcs", enabled=False, interval_sec=120, config={"url": "https://b.com"})
        db.add_all([t1, t2])
        db.commit()
        db.refresh(t1)
        db.refresh(t2)
        t1_id, t2_id = t1.id, t2.id
    finally:
        db.close()

    added, removed, rescheduled = [], [], []

    class FakeScheduler:
        def __init__(self):
            self.jobs = {}

        def get_jobs(self):
            return list(self.jobs.values())

        def add_job(self, fn, trigger, seconds, args, id, replace_existing, next_run_time):
            added.append(id)
            self.jobs[id] = SimpleNamespace(id=id)

        def remove_job(self, id):
            removed.append(id)
            self.jobs.pop(id, None)

        def reschedule_job(self, id, trigger, seconds):
            rescheduled.append(id)

    sched = FakeScheduler()
    monkeypatch.setattr(engine_mod, "_scheduler", sched)

    engine_mod.sync_jobs()
    assert f"grab:{t1_id}" in added
    assert f"grab:{t2_id}" not in added

    # 再次 sync：间隔未变，不应 reschedule
    engine_mod.sync_jobs()
    assert rescheduled == []

    # 模拟旧 job 存在但任务被停用：必须 remove
    sched.jobs[f"grab:{t2_id}"] = SimpleNamespace(id=f"grab:{t2_id}")
    engine_mod.sync_jobs()
    assert f"grab:{t2_id}" in removed


def test_event_bus_cross_thread_broadcast(temp_db):
    async def _run():
        loop = asyncio.get_running_loop()
        events.bus.set_loop(loop)
        q = await events.bus.subscribe()
        try:
            import threading

            def bg():
                events.emit("info", "from-bg-thread", provider="test")

            t = threading.Thread(target=bg)
            t.start()
            t.join()
            payload = await asyncio.wait_for(q.get(), timeout=2)
            assert payload["message"] == "from-bg-thread"
        finally:
            await events.bus.unsubscribe(q)
            events.bus.set_loop(None)

    asyncio.run(_run())


def test_oracle_random_rest_short_duration_and_copy(temp_db, monkeypatch):
    from datetime import datetime

    from app.providers.oracle import OracleProvider

    db = temp_db()
    try:
        t = Task(name="oci-rest", provider="oracle", enabled=True, config={"shape": "A1:2:12", "rest_probability": 1.0})
        db.add(t)
        db.commit()
        db.refresh(t)
        tid = t.id
    finally:
        db.close()

    monkeypatch.setattr(OracleProvider, "attempt", lambda self, task, account, creds: AttemptResult(ok=True, in_stock=False, message="无可用主机"))
    r1 = engine_mod.run_task_once(tid, force=False)
    assert r1["status"] == "no_stock"

    db = temp_db()
    try:
        t = db.query(Task).filter(Task.id == tid).first()
        assert t.cooldown_until is not None
        delta = (t.cooldown_until - datetime.now()).total_seconds()
        assert 450 <= delta <= 730
    finally:
        db.close()

    r2 = engine_mod.run_task_once(tid, force=False)
    assert r2["status"] == "skipped:cooldown"
    assert r2["kind"] == "rest"
    assert "随机长休中" in r2["message"]
    assert "限流冷却中" not in r2["message"]


def test_dingtalk_webhook_error_detection_and_signing(temp_db, monkeypatch):
    db = temp_db()
    try:
        db.query(Setting).filter(Setting.key == "notify_channels").first().value = {
            "telegram": {"enabled": False},
            "bark": {"enabled": False},
            "webhook": {"enabled": True, "url": "https://oapi.dingtalk.com/robot/send?access_token=abc", "secret": "SECtest", "type": "dingtalk"},
        }
        db.commit()
    finally:
        db.close()

    seen_urls: list[str] = []

    def fake_reject(url, content=None, headers=None, timeout=15):
        seen_urls.append(url)
        return SimpleNamespace(status_code=200, text='{"errcode":310000}', json=lambda: {"errcode": 310000, "errmsg": "keywords not in content"})

    monkeypatch.setattr(notifier.httpx, "post", fake_reject)
    assert notifier.send_webhook("测试", "内容") is False
    assert "timestamp=" in seen_urls[0] and "sign=" in seen_urls[0]

    def fake_ok(url, content=None, headers=None, timeout=15):
        return SimpleNamespace(status_code=200, text='{"errcode":0}', json=lambda: {"errcode": 0, "errmsg": "ok"})

    monkeypatch.setattr(notifier.httpx, "post", fake_ok)
    assert notifier.send_webhook("云猎哨兵", "测试内容") is True

