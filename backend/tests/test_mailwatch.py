"""IMAP 邮箱监控测试：英文日期、HTML-only 正文解析、UID 持久化防重连漏检。"""
from __future__ import annotations

from datetime import datetime
from email.message import EmailMessage

from app import mailwatch
from app.models import Setting


def test_format_imap_date_is_english():
    assert mailwatch._format_imap_date(datetime(2026, 12, 5)) == "05-Dec-2026"
    assert mailwatch._format_imap_date(datetime(2026, 1, 19)) == "19-Jan-2026"


def test_body_of_html_only_email():
    msg = EmailMessage()
    msg["Subject"] = "Budget Alert"
    msg.set_content("<html><body><h1>Budget Exceeded</h1><p>Over $0.70</p></body></html>", subtype="html")
    body = mailwatch._body_of(msg)
    assert "Budget Exceeded" in body
    assert "Over $0.70" in body
    assert "<h1>" not in body


def test_uid_persistence_prevents_missed_alert_after_reconnect(temp_db, monkeypatch):
    # 配置 IMAP
    db = temp_db()
    try:
        db.query(Setting).filter(Setting.key == "imap_config").first().value = {
            "host": "imap.example.com",
            "port": 993,
            "user": "u@example.com",
            "password": "pw",
            "use_ssl": True,
            "sender_domains": "oracle.com",
            "trigger_token": "tok-abc",
        }
        db.commit()
    finally:
        db.close()

    uid_list = [b"10", b"11"]
    alert_msg = EmailMessage()
    alert_msg["From"] = "Oracle Billing <billing@oracle.com>"
    alert_msg["Subject"] = "Budget Alert"
    alert_msg.set_content("Your account budget exceeded. token: tok-abc")
    alert_bytes = alert_msg.as_bytes()

    class FakeIMAP:
        def noop(self):
            return ("OK", [])

        def select(self, mailbox, readonly=True):
            return ("OK", [b"2"])

        def uid(self, cmd, *args):
            if cmd == "search":
                return ("OK", [b" ".join(uid_list)])
            if cmd == "fetch":
                return ("OK", [(b"12 (RFC822)", alert_bytes)])
            raise AssertionError(f"unexpected uid cmd: {cmd}")

        def logout(self):
            pass

    tripped: list[tuple[str, str]] = []
    monkeypatch.setattr(mailwatch, "_login", lambda factory, user, pw: FakeIMAP())
    monkeypatch.setattr(mailwatch.breaker, "trip", lambda reason, source="manual": tripped.append((reason, source)) or True)

    # 第 1 次连接：建立基线并持久化 UID 10, 11
    r1 = mailwatch.check_mail()
    assert r1["baseline"] is True
    assert tripped == []

    # 模拟 25 分钟主动重连或空闲断连期间新邮件 UID 12 到达
    mailwatch._close_session()
    uid_list.append(b"12")

    r2 = mailwatch.check_mail()
    assert r2["status"] == "tripped"
    assert len(tripped) == 1 and tripped[0][1] == "mail"
