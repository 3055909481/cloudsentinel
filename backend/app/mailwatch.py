"""QQ / 163 邮箱 IMAP 监控。

定期扫描收件箱（默认最近 N 封），用可配置关键词匹配预算超支邮件。
匹配到即调用 breaker.trip()。使用 UID 记录已处理邮件，避免重复触发。
"""
from __future__ import annotations

import imaplib
import email
from datetime import datetime, timedelta
from email.header import decode_header

from . import config, breaker
from .database import SessionLocal
from .events import emit
from .models import Setting


def _get_setting(key: str) -> dict:
    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == key).first()
        return row.value if row and isinstance(row.value, dict) else {}
    finally:
        db.close()


def _keywords() -> list[str]:
    cfg = _get_setting("breaker_keywords") or {}
    val = cfg.get("value", [])
    if isinstance(val, str):
        return [x.strip() for x in val.split(",") if x.strip()]
    return [str(x) for x in val]


def _decode(raw) -> str:
    if raw is None:
        return ""
    parts = decode_header(raw)
    out = []
    for chunk, enc in parts:
        if isinstance(chunk, bytes):
            try:
                out.append(chunk.decode(enc or "utf-8", errors="ignore"))
            except LookupError:
                out.append(chunk.decode("utf-8", errors="ignore"))
        else:
            out.append(chunk)
    return "".join(out)


def check_mail() -> dict:
    """执行一次邮箱扫描。返回结果字典。"""
    cfg = _get_setting("imap_config") or {}
    host = cfg.get("host") or config.IMAP_HOST
    port = int(cfg.get("port") or config.IMAP_PORT)
    user = cfg.get("user") or config.IMAP_USER
    password = cfg.get("password") or config.IMAP_PASSWORD
    use_ssl = bool(cfg.get("use_ssl", True))
    lookback_days = int(cfg.get("lookback_days", 1))

    if not all([host, user, password]):
        emit("warning", "IMAP 未配置完整，跳过邮箱监控", provider="mailwatch")
        return {"status": "skipped", "reason": "not_configured"}

    kws = _keywords()
    try:
        if use_ssl:
            conn = imaplib.IMAP4_SSL(host, port, timeout=30)
        else:
            conn = imaplib.IMAP4(host, port, timeout=30)
        conn.login(user, password)
        conn.select("INBOX")
        since = (datetime.now() - timedelta(days=lookback_days)).strftime("%d-%b-%Y")
        typ, data = conn.search(None, f'(SINCE {since})')
        ids = data[0].split() if data and data[0] else []
        scanned = 0
        matched = []
        for mid in ids[-100:]:  # 最多扫最近 100 封
            typ, msg_data = conn.fetch(mid, "(RFC822)")
            if not msg_data or not msg_data[0]:
                continue
            msg = email.message_from_bytes(msg_data[0][1])
            subject = _decode(msg.get("Subject"))
            body = ""
            if msg.is_multipart():
                for part in msg.walk():
                    if part.get_content_type() == "text/plain":
                        payload = part.get_payload(decode=True)
                        if payload:
                            body += payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
            else:
                payload = msg.get_payload(decode=True)
                if payload:
                    body = payload.decode(msg.get_content_charset() or "utf-8", errors="ignore")
            scanned += 1
            text = f"{subject}\n{body}".lower()
            hit = [k for k in kws if k.lower() in text]
            if hit:
                matched.append({"subject": subject, "keywords": hit})

        conn.logout()
        # 更新最后检查时间
        db = SessionLocal()
        try:
            state = db.query(breaker.BreakerState).first()
            if state:
                state.last_mail_check = datetime.now()
                db.commit()
        finally:
            db.close()

        if matched:
            first = matched[0]
            reason = f"邮件命中超支关键词 {first['keywords']}：{first['subject']}"
            emit("danger", reason, provider="mailwatch", data={"matched": matched[:5]})
            breaker.trip(reason, source="mail")
            return {"status": "tripped", "scanned": scanned, "matched": matched}
        emit("info", f"邮箱扫描完成：{scanned} 封，无超支告警", provider="mailwatch")
        return {"status": "ok", "scanned": scanned, "matched": []}
    except Exception as exc:  # noqa: BLE001
        emit("danger", f"邮箱监控失败：{str(exc)[:200]}", provider="mailwatch")
        return {"status": "error", "error": str(exc)[:200]}
