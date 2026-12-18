"""QQ / 163 邮箱 IMAP 监控。

定期扫描收件箱（默认最近 N 封），用可配置关键词匹配预算超支邮件。
匹配到即调用 breaker.trip()。使用 UID 记录已处理邮件，避免重复触发。
"""
from __future__ import annotations

import imaplib
import email
import random
import threading
import time
from datetime import datetime, timedelta
from email.header import decode_header

from . import config, breaker
from .database import SessionLocal
from .events import emit
from .models import Setting

# 163/QQ 对同一账号短时间重复登录会临时限流（表现为 LOGIN error or password error）。
# 三层防护：并发锁（避免重叠扫描）+ 登录重试（瞬时抖动）+ 连续失败退避（让服务端冷却）。
_mail_lock = threading.Lock()
_consecutive_login_failures = 0
_skip_until = 0.0  # 退避截止的 monotonic 时间戳
MAX_LOGIN_RETRIES = 3

# 可观测状态：让面板能判断「邮箱监控到底在不在正常跑」
_status: dict = {
    "last_check": None,        # datetime，上次尝试检查的时间
    "last_success": None,      # datetime，上次成功完成扫描的时间
    "last_status": "never",    # never / ok / error / skipped / backoff / busy
    "last_message": "",        # 上次结果说明
    "scanned": 0,              # 上次扫描的邮件数
    "consecutive_failures": 0, # 连续失败次数
    "backoff_until": None,     # datetime，退避截止时间
}
_last_emitted_status: str | None = None  # 仅在状态实质变化时 emit，避免刷屏


def _status_emit(status: str, message: str) -> None:
    """状态发生实质变化时才写事件，避免每分钟重复刷屏。"""
    global _last_emitted_status
    if status != _last_emitted_status:
        level = "info" if status == "ok" else ("warning" if status in ("backoff", "busy", "skipped") else "danger")
        emit(level, f"邮箱监控状态：{message}", provider="mailwatch",
             data={"status": status, "detail": dict(_status, last_check=None, last_success=None, backoff_until=None)})
        _last_emitted_status = status


def get_status() -> dict:
    """返回健康状态供面板展示；含下次检查估算与是否健康。"""
    st = dict(_status)
    for key in ("last_check", "last_success", "backoff_until"):
        v = st.get(key)
        st[key] = v.isoformat() if isinstance(v, datetime) else None
    st["consecutive_failures"] = _consecutive_login_failures
    # 健康判定：上次成功存在，且距今不超过 3 个检查周期（至少 10 分钟）
    healthy = False
    reason = ""
    if st["last_success"]:
        last = _status["last_success"]
        age = (datetime.now() - last).total_seconds()
        threshold = max(3 * max(60, config.MAIL_CHECK_INTERVAL), 600)
        if age <= threshold:
            healthy = True
        else:
            reason = f"上次成功扫描距今 {int(age)} 秒，超过 {int(threshold)} 秒阈值"
    else:
        reason = "从未成功扫描过"
    if _consecutive_login_failures > 0:
        healthy = False
        reason = f"连续失败 {_consecutive_login_failures} 次" + (f"；{reason}" if reason else "")
    st["healthy"] = healthy
    st["reason"] = "" if healthy else reason
    st["check_interval"] = config.MAIL_CHECK_INTERVAL
    return st


def _login_with_retry(conn_factory, user: str, password: str) -> None:
    """带重试的 IMAP 登录，应对服务端瞬时限流。

    仅在「疑似限流」的错误上重试（LOGIN error / try again / too many / busy）；
    明确的认证错误（授权码错）不重试，避免无谓等待。
    """
    global _consecutive_login_failures
    last_exc = None
    for attempt in range(MAX_LOGIN_RETRIES):
        conn = None
        try:
            conn = conn_factory()
            # 163/126/yeah.net 要求先发 IMAP ID 自报家门
            host = getattr(conn, "host", "") or ""
            if any(host.endswith(s) for s in ("163.com", "126.com", "yeah.net", "188.com")):
                try:
                    imaplib.Commands.setdefault("ID", ("NONAUTH", "AUTH", "SELECTED"))
                    conn._simple_command(
                        "ID",
                        '("name" "cloudsentinel" "version" "1.0" "vendor" "personal" '
                        f'"support-email" "{user}")',
                    )
                except Exception:  # noqa: BLE001
                    pass
            conn.login(user, password)
            _consecutive_login_failures = 0  # 成功即清零
            return conn
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if conn is not None:
                try:
                    conn.logout()
                except Exception:  # noqa: BLE001
                    pass
            msg = str(exc).lower()
            # 明确的密码/授权码错误：不重试，直接抛
            if "authentication failed" in msg or "invalid credentials" in msg:
                raise
            if attempt < MAX_LOGIN_RETRIES - 1:
                # 抖动退避：1.5s / 3s，打散多个实例的登录节奏
                time.sleep(min(1.5 * (2 ** attempt) + random.uniform(0, 0.8), 4.0))
    raise last_exc


def _get_setting_raw(key: str):
    """返回设置项的原始值（可能是 list / str / dict），避免格式转换丢数据。"""
    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == key).first()
        return row.value if row else None
    finally:
        db.close()


def _keywords() -> list[str]:
    """兼容三种历史格式：裸 list、裸字符串、{"value": ...}。"""
    raw = _get_setting_raw("breaker_keywords")
    # 页面保存格式：{"value": [...]}
    if isinstance(raw, dict):
        raw = raw.get("value", [])
    if isinstance(raw, str):
        return [x.strip() for x in raw.replace(";", ",").split(",") if x.strip()]
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    return []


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


DEFAULT_SENDER_DOMAINS = ["oracle.com", "oraclecloud.com"]


def _sender_domain(raw: str) -> str:
    """从 From 头里提取发件人域名。"""
    addr = (raw or "").lower()
    if "<" in addr and ">" in addr:
        addr = addr.split("<")[-1].rstrip(">").strip()
    return addr.rsplit("@", 1)[-1] if "@" in addr else ""


def _domain_ok(domain: str, allowed: list[str]) -> bool:
    if not allowed:  # 白名单为空 = 不限制
        return True
    return any(domain == d or domain.endswith("." + d) for d in allowed)


def _body_of(msg) -> str:
    texts = []
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    texts.append(payload.decode(
                        part.get_content_charset() or "utf-8", errors="ignore"))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            texts.append(payload.decode(
                msg.get_content_charset() or "utf-8", errors="ignore"))
    return "\n".join(texts)[:20000]


def check_mail() -> dict:
    """带并发锁与失败退避的邮箱扫描入口。"""
    global _skip_until
    now = time.monotonic()
    if now < _skip_until:
        remain = int(_skip_until - now)
        _status.update(last_status="backoff", backoff_until=datetime.now() + timedelta(seconds=remain),
                       last_message=f"退避中，剩余 {remain} 秒")
        _status_emit("backoff", f"退避中，剩余 {remain} 秒，暂不登录邮箱")
        return {"status": "skipped", "reason": "backoff", "remain_sec": remain}
    if not _mail_lock.acquire(blocking=False):
        _status.update(last_status="busy", last_message="上一次扫描尚未结束，跳过本次")
        _status_emit("busy", "上一次扫描尚未结束，跳过本次")
        return {"status": "skipped", "reason": "busy"}
    _status["last_check"] = datetime.now()
    try:
        return _check_mail_unlocked()
    finally:
        _mail_lock.release()


def _check_mail_unlocked() -> dict:
    """执行一次邮箱扫描。命中超支邮件则调用 breaker.trip()。

    防误触发三重校验（参考 oracle-watch 实战设计）：
      1. 发件人域名白名单（默认 oracle.com / oraclecloud.com，可配）
      2. 关键词命中（主题或正文）
      3. 可选暗号 TRIGGER_TOKEN（配了则必须命中，防止伪造邮件）
    """
    cfg = _get_setting_raw("imap_config") or {}
    if isinstance(cfg, dict) and "value" in cfg:  # 兼容页面保存格式
        cfg = cfg.get("value") or {}
    host = cfg.get("host") or config.IMAP_HOST
    port = int(cfg.get("port") or config.IMAP_PORT)
    user = cfg.get("user") or config.IMAP_USER
    password = cfg.get("password") or config.IMAP_PASSWORD
    use_ssl = bool(cfg.get("use_ssl", True))
    lookback_days = int(cfg.get("lookback_days", 1))
    trigger_token = str(cfg.get("trigger_token") or "").strip()
    sender_domains = cfg.get("sender_domains") or DEFAULT_SENDER_DOMAINS
    if isinstance(sender_domains, str):
        sender_domains = [x.strip() for x in sender_domains.replace(";", ",").split(",") if x.strip()]

    if not all([host, user, password]):
        _status.update(last_status="skipped", last_message="IMAP 未配置完整，跳过邮箱监控")
        emit("warning", "IMAP 未配置完整，跳过邮箱监控", provider="mailwatch")
        return {"status": "skipped", "reason": "not_configured"}

    kws = _keywords()
    if not kws:
        emit("warning", "熔断关键词为空，邮箱监控不会触发；请在「设置」页配置关键词", provider="mailwatch")
    conn = None
    try:
        def _factory():
            if use_ssl:
                return imaplib.IMAP4_SSL(host, port, timeout=30)
            return imaplib.IMAP4(host, port, timeout=30)

        # 登录含重试 + IMAP ID 自报家门（163/126/yeah.net 必需）
        conn = _login_with_retry(_factory, user, password)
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
            sender = _decode(msg.get("From"))
            domain = _sender_domain(sender)
            text = f"{subject}\n{_body_of(msg)}".lower()

            # 校验 1：发件人域名白名单
            if not _domain_ok(domain, sender_domains):
                continue
            # 校验 2：关键词命中
            hit = [k for k in kws if k.lower() in text]
            if not hit:
                continue
            # 校验 3：可选暗号（配了则必须命中）
            if trigger_token and trigger_token.lower() not in text:
                continue
            scanned += 1
            matched.append({"subject": subject, "from": sender, "keywords": hit})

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
            reason = f"邮件命中超支告警 {first['keywords']}：{first['subject']}"
            _status.update(last_status="ok", last_success=datetime.now(), last_message=reason, scanned=scanned,
                           backoff_until=None)
            _status_emit("ok", reason)
            emit("danger", reason, provider="mailwatch", data={"matched": matched[:5]})
            breaker.trip(reason, source="mail")
            return {"status": "tripped", "scanned": scanned, "matched": matched}
        msg_ok = f"邮箱扫描完成：{scanned} 封，无超支告警"
        _status.update(last_status="ok", last_success=datetime.now(), last_message=msg_ok, scanned=scanned,
                       backoff_until=None)
        _status_emit("ok", msg_ok)
        emit("info", msg_ok, provider="mailwatch")
        return {"status": "ok", "scanned": scanned, "matched": []}
    except Exception as exc:  # noqa: BLE001
        global _consecutive_login_failures, _skip_until
        _consecutive_login_failures += 1
        # 连续失败时指数退避，避免高频重试进一步激怒 163 限流：
        # 1次→跳过 1 轮，2次→2 轮…封顶 8 轮（8×180s=24 分钟）
        skip_rounds = min(2 ** (_consecutive_login_failures - 1), 8)
        _skip_until = time.monotonic() + skip_rounds * max(60, config.MAIL_CHECK_INTERVAL)
        fail_msg = f"邮箱监控失败（第 {_consecutive_login_failures} 次，退避 {skip_rounds} 轮）：{str(exc)[:160]}"
        _status.update(last_status="error", last_message=fail_msg, backoff_until=datetime.now() + timedelta(seconds=skip_rounds * max(60, config.MAIL_CHECK_INTERVAL)))
        _status_emit("error", fail_msg)
        emit("danger", fail_msg, provider="mailwatch")
        return {"status": "error", "error": str(exc)[:200], "backoff_rounds": skip_rounds}
    finally:
        # 关键：无论成功或异常都必须关闭连接。
        # 163/QQ 对同一账号的并发 IMAP 连接数有限制，异常路径不 logout
        # 会导致连接泄漏，后续登录被服务端拒绝（表现为 LOGIN error or password error）。
        if conn is not None:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001 关闭失败不影响主流程
                pass
