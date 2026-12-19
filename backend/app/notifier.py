"""通知总线：邮件（SMTP） + Telegram / Bark / Webhook（飞书/钉钉/企业微信/通用）。

多渠道并行分发：抢特价机秒级通知依赖 Telegram/Bark/Webhook，邮件作为兜底归档。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import smtplib
import ssl
import time
from dataclasses import dataclass
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from . import config
from .database import SessionLocal
from .events import emit
from .models import Setting


@dataclass
class MailConfig:
    host: str
    port: int
    user: str
    password: str
    sender: str
    receivers: list[str]
    use_ssl: bool = True


def _get_setting(key: str):
    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == key).first()
        return row.value if row is not None else None
    finally:
        db.close()


def load_mail_config() -> MailConfig:
    """优先使用页面配置，其次环境变量。"""
    raw_cfg = _get_setting("smtp_config")
    cfg = raw_cfg if isinstance(raw_cfg, dict) else {}
    if "value" in cfg and isinstance(cfg["value"], dict):
        cfg = cfg["value"]
    host = cfg.get("host") or config.SMTP_HOST
    port = int(cfg.get("port") or config.SMTP_PORT)
    user = cfg.get("user") or config.SMTP_USER
    password = cfg.get("password") or config.SMTP_PASSWORD
    sender = cfg.get("sender") or config.SMTP_FROM or user
    receivers_cfg = _get_setting("notify_email")
    # 兼容两种存储格式：{"value": "a,b"}（初始化）与 "a,b"（页面保存）
    if isinstance(receivers_cfg, dict):
        receivers = receivers_cfg.get("value", "")
    else:
        receivers = receivers_cfg
    if isinstance(receivers, str):
        receivers = [r.strip() for r in receivers.replace(";", ",").split(",") if r.strip()]
    elif isinstance(receivers, list):
        receivers = [str(r).strip() for r in receivers if str(r).strip()]
    else:
        receivers = []
    return MailConfig(
        host=host,
        port=port,
        user=user,
        password=password,
        sender=sender,
        receivers=receivers,
        use_ssl=bool(cfg.get("use_ssl", port == 465)),
    )


def send_email(subject: str, body: str, *, html: bool = False) -> bool:
    cfg = load_mail_config()
    if not all([cfg.host, cfg.user, cfg.password]) or not cfg.receivers:
        emit("warning", "邮件通知未配置完整，已跳过发送", provider="notify")
        return False

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(subject, "utf-8")
    msg["From"] = formataddr((str(Header("云猎哨兵", "utf-8")), cfg.sender))
    msg["To"] = ", ".join(cfg.receivers)
    msg.attach(MIMEText(body, "html" if html else "plain", "utf-8"))

    try:
        if cfg.use_ssl:
            context = ssl.create_default_context()
            with smtplib.SMTP_SSL(cfg.host, cfg.port, context=context, timeout=30) as s:
                s.login(cfg.user, cfg.password)
                s.sendmail(cfg.sender, cfg.receivers, msg.as_string())
        else:
            with smtplib.SMTP(cfg.host, cfg.port, timeout=30) as s:
                s.starttls(context=ssl.create_default_context())
                s.login(cfg.user, cfg.password)
                s.sendmail(cfg.sender, cfg.receivers, msg.as_string())
        emit("success", f"邮件已发送：{subject}", provider="notify")
        return True
    except Exception as exc:  # noqa: BLE001 通知失败不应中断主流程
        emit("danger", f"邮件发送失败：{exc}", provider="notify")
        return False


DEFAULT_CHANNELS = {
    "telegram": {"enabled": False, "bot_token": "", "chat_id": "", "api_base": "https://api.telegram.org"},
    "bark": {"enabled": False, "url": "", "sound": "alarm", "group": "CloudSentinel"},
    "webhook": {"enabled": False, "url": "", "secret": "", "type": "generic"},
}


def load_channels_config() -> dict:
    """读取多渠道推送配置（兼容 {"value": ...} 格式）。"""
    raw = _get_setting("notify_channels")
    if isinstance(raw, dict) and "value" in raw and isinstance(raw["value"], dict):
        raw = raw["value"]
    data = raw if isinstance(raw, dict) else {}
    out: dict = {}
    for name, defaults in DEFAULT_CHANNELS.items():
        merged = dict(defaults)
        if isinstance(data.get(name), dict):
            merged.update(data[name])
        out[name] = merged
    return out


def send_telegram(subject: str, body: str, *, url: str = "") -> bool:
    cfg = load_channels_config()["telegram"]
    token = str(cfg.get("bot_token") or "").strip()
    chat_id = str(cfg.get("chat_id") or "").strip()
    api_base = str(cfg.get("api_base") or "https://api.telegram.org").rstrip("/")
    if not token or not chat_id:
        emit("warning", "Telegram 未配置 bot_token 或 chat_id，已跳过", provider="notify")
        return False
    text = f"{subject}\n\n{body}"
    payload: dict = {"chat_id": chat_id, "text": text[:4000], "disable_web_page_preview": False}
    if url:
        payload["reply_markup"] = {"inline_keyboard": [[{"text": "立即打开购买/付款链接", "url": url}]]}
    try:
        resp = httpx.post(f"{api_base}/bot{token}/sendMessage", json=payload, timeout=15)
        if resp.status_code == 200 and resp.json().get("ok"):
            emit("success", f"Telegram 已发送：{subject}", provider="notify")
            return True
        emit("danger", f"Telegram 发送失败 (HTTP {resp.status_code})：{resp.text[:160]}", provider="notify")
        return False
    except Exception as exc:  # noqa: BLE001
        emit("danger", f"Telegram 发送异常：{exc}", provider="notify")
        return False


def send_bark(subject: str, body: str, *, url: str = "") -> bool:
    cfg = load_channels_config()["bark"]
    bark_url = str(cfg.get("url") or "").strip().rstrip("/")
    if not bark_url:
        emit("warning", "Bark 未配置推送 URL，已跳过", provider="notify")
        return False
    payload: dict = {
        "title": subject,
        "body": body[:1000],
        "group": str(cfg.get("group") or "CloudSentinel"),
        "sound": str(cfg.get("sound") or "alarm"),
    }
    if url:
        payload["url"] = url
    try:
        resp = httpx.post(bark_url, json=payload, timeout=15)
        if 200 <= resp.status_code < 300:
            emit("success", f"Bark 已发送：{subject}", provider="notify")
            return True
        emit("danger", f"Bark 发送失败 (HTTP {resp.status_code})：{resp.text[:160]}", provider="notify")
        return False
    except Exception as exc:  # noqa: BLE001
        emit("danger", f"Bark 发送异常：{exc}", provider="notify")
        return False


def send_webhook(subject: str, body: str, *, url: str = "", meta: dict | None = None) -> bool:
    cfg = load_channels_config()["webhook"]
    hook_url = str(cfg.get("url") or "").strip()
    hook_type = str(cfg.get("type") or "generic").lower()
    secret = str(cfg.get("secret") or "").strip()
    if not hook_url:
        emit("warning", "Webhook 未配置 URL，已跳过", provider="notify")
        return False
    text = f"{subject}\n{body}" + (f"\n{url}" if url else "")
    if hook_type == "feishu":
        payload = {"msg_type": "text", "content": {"text": text}}
    elif hook_type in ("dingtalk", "wecom"):
        payload = {"msgtype": "text", "text": {"content": text}}
    else:
        payload = {"title": subject, "body": body, "url": url, "meta": meta or {}}
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if secret and hook_type == "dingtalk":
        timestamp = str(int(time.time() * 1000))
        string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
        sign = base64.b64encode(
            hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
        ).decode("utf-8")
        parts = urlparse(hook_url)
        q = dict(parse_qsl(parts.query, keep_blank_values=True))
        q["timestamp"] = timestamp
        q["sign"] = sign
        hook_url = urlunparse(parts._replace(query=urlencode(q)))
    elif secret and hook_type == "generic":
        sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        headers["X-Signature-256"] = f"sha256={sig}"
    try:
        resp = httpx.post(hook_url, content=raw, headers=headers, timeout=15)
        if 200 <= resp.status_code < 300:
            # 钉钉/企微/飞书在业务校验失败时仍返回 HTTP 200，需解析 JSON 确认错误码
            if hook_type in ("dingtalk", "wecom", "feishu"):
                try:
                    data = resp.json()
                except Exception:  # noqa: BLE001
                    data = None
                if isinstance(data, dict):
                    if hook_type in ("dingtalk", "wecom") and data.get("errcode", 0) != 0:
                        emit("danger", f"Webhook ({hook_type}) 被拒绝：{data.get('errmsg') or data}", provider="notify")
                        return False
                    if hook_type == "feishu" and (data.get("code", 0) != 0 or data.get("StatusCode", 0) != 0):
                        emit("danger", f"Webhook (feishu) 被拒绝：{data.get('msg') or data.get('StatusMessage') or data}", provider="notify")
                        return False
            emit("success", f"Webhook ({hook_type}) 已发送：{subject}", provider="notify")
            return True
        emit("danger", f"Webhook 发送失败 (HTTP {resp.status_code})：{resp.text[:160]}", provider="notify")
        return False
    except Exception as exc:  # noqa: BLE001
        emit("danger", f"Webhook 发送异常：{exc}", provider="notify")
        return False


def notify(subject: str, body: str, *, html: bool = False, url: str = "", meta: dict | None = None) -> bool:
    """统一多渠道通知入口：并行触发所有已启用/已配置渠道，任一成功返回 True。"""
    results: dict[str, bool] = {}
    mail_cfg = load_mail_config()
    if all([mail_cfg.host, mail_cfg.user, mail_cfg.password]) and mail_cfg.receivers:
        results["email"] = send_email(subject, body, html=html)
    channels = load_channels_config()
    if channels["telegram"].get("enabled"):
        results["telegram"] = send_telegram(subject, body, url=url)
    if channels["bark"].get("enabled"):
        results["bark"] = send_bark(subject, body, url=url)
    if channels["webhook"].get("enabled"):
        results["webhook"] = send_webhook(subject, body, url=url, meta=meta)
    if not results:
        emit("warning", "没有任何通知渠道已配置并启用，已跳过发送", provider="notify")
        return False
    return any(results.values())


def test_notifications(channel: str | None = None) -> dict:
    """测试指定渠道或全部已启用渠道，返回 {"ok": bool, "results": {...}}。"""
    subject = "云猎哨兵 · 测试通知"
    body = "这是一条测试通知。如果你收到，说明当前通知渠道配置正确。"
    ch = (channel or "").strip().lower()
    results: dict[str, bool] = {}
    if ch == "email":
        results["email"] = send_email(subject, body)
    elif ch == "telegram":
        results["telegram"] = send_telegram(subject, body, url="https://example.com")
    elif ch == "bark":
        results["bark"] = send_bark(subject, body, url="https://example.com")
    elif ch == "webhook":
        results["webhook"] = send_webhook(subject, body, url="https://example.com", meta={"test": True})
    else:
        mail_cfg = load_mail_config()
        if all([mail_cfg.host, mail_cfg.user, mail_cfg.password]) and mail_cfg.receivers:
            results["email"] = send_email(subject, body)
        channels = load_channels_config()
        if channels["telegram"].get("enabled"):
            results["telegram"] = send_telegram(subject, body, url="https://example.com")
        if channels["bark"].get("enabled"):
            results["bark"] = send_bark(subject, body, url="https://example.com")
        if channels["webhook"].get("enabled"):
            results["webhook"] = send_webhook(subject, body, url="https://example.com", meta={"test": True})
    return {"ok": bool(results) and any(results.values()), "results": results}
