"""通知总线：邮件通道（SMTP_SSL / STARTTLS）。

用户选择仅邮件通知。渠道做成策略字典，后续加 TG/飞书只需在这里加一个函数。
"""
from __future__ import annotations

import smtplib
import ssl
from dataclasses import dataclass
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from typing import Callable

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


def _get_setting(key: str) -> dict:
    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == key).first()
        return row.value if row and isinstance(row.value, dict) else {}
    finally:
        db.close()


def load_mail_config() -> MailConfig:
    """优先使用页面配置，其次环境变量。"""
    cfg = _get_setting("smtp_config") or {}
    host = cfg.get("host") or config.SMTP_HOST
    port = int(cfg.get("port") or config.SMTP_PORT)
    user = cfg.get("user") or config.SMTP_USER
    password = cfg.get("password") or config.SMTP_PASSWORD
    sender = cfg.get("sender") or config.SMTP_FROM or user
    receivers_cfg = _get_setting("notify_email") or {}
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


def notify(subject: str, body: str, *, html: bool = False) -> bool:
    """统一通知入口。"""
    return send_email(subject, body, html=html)
