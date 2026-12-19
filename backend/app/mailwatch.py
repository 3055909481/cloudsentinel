"""QQ / 163 邮箱 IMAP 监控。

定期扫描收件箱（默认最近 N 封），用可配置关键词匹配预算超支邮件。
匹配到即调用 breaker.trip()。使用 UID 记录已处理邮件，避免重复触发。
"""
from __future__ import annotations

import imaplib
import email
import threading
import time
from datetime import datetime, timedelta
from email.header import decode_header

from . import config, breaker
from .database import SessionLocal
from .events import emit
from .models import Setting

# 163/QQ 对同一账号短时间重复登录会临时限流（表现为 LOGIN error or password error）。
# 采用「长连接 + NOOP」策略：登录一次保持连接，后续每轮只用 NOOP 探活 + 查新邮件，
# 连接断开才重登。登录频率从每分钟 1 次降到每 30 分钟 1 次（163 空闲超时后重连）。
_mail_lock = threading.Lock()
_consecutive_login_failures = 0
_skip_until = 0.0  # 退避截止的 monotonic 时间戳

# 持久会话：跨调度复用同一条 IMAP 连接，避免反复 LOGIN。
# key = host/user 指纹，配置变化即失效重连；seen_uids 记录已处理邮件，防止重复触发。
_session: dict = {
    "conn": None,
    "key": "",
    "seen_uids": set(),
    "connected_at": 0.0,
    "retry_after": 0.0,  # 重连失败后的冷却时间戳（monotonic）
}
SESSION_MAX_AGE = 1500  # 25 分钟主动重连一次，规避服务端空闲断开（163 通常 30 分钟）


def _close_session() -> None:
    """关闭并清空持久会话（重连/配置变化时调用）。"""
    conn = _session.get("conn")
    if conn is not None:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            try:
                conn.shutdown()
            except Exception:  # noqa: BLE001
                pass
    _session["conn"] = None
    _session["key"] = ""
    _session["seen_uids"] = set()
    _session["connected_at"] = 0.0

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
_session_logged = False  # 「长连接已建立」只记录一次，避免断连重连反复刷屏


def _status_emit(status: str, message: str) -> None:
    """状态发生实质变化时才写事件，避免每分钟重复刷屏。

    级别约定：
      - ok / backoff / busy / skipped → info（正常流程或临时跳过）
      - error → warning：长连接被服务端空闲断开（Connection reset）是预期现象，
        会自动重连，属可恢复的临时故障，不该用「告警」红；真正的红色告警
        只留给「邮件命中超支」（见 check_mail 里独立的 emit("danger", ...)）。
    """
    global _last_emitted_status
    if status != _last_emitted_status:
        level = "warning" if status == "error" else "info"
        emit(level, f"邮箱监控状态：{message}", provider="mailwatch",
             data={"status": status, "detail": dict(_status, last_check=None, last_success=None, backoff_until=None)})
        _last_emitted_status = status


def get_mail_interval() -> int:
    """公开：当前邮箱检查周期（秒），供调度器使用。"""
    return _get_mail_interval()


def get_status() -> dict:
    """返回健康状态供面板展示；含下次检查估算与是否健康。"""
    st = dict(_status)
    for key in ("last_check", "last_success", "backoff_until"):
        v = st.get(key)
        st[key] = v.isoformat() if isinstance(v, datetime) else None
    st["consecutive_failures"] = _consecutive_login_failures
    interval = _get_mail_interval()
    # 健康判定：上次成功存在，且距今不超过 3 个检查周期（至少 10 分钟）
    healthy = False
    reason = ""
    if st["last_success"]:
        last = _status["last_success"]
        age = (datetime.now() - last).total_seconds()
        threshold = max(3 * interval, 600)
        if age <= threshold:
            healthy = True
        else:
            reason = f"上次成功扫描距今 {int(age)} 秒，超过 {int(threshold)} 秒阈值"
    else:
        reason = "从未成功扫描过"
    # 关键：连续失败次数>0 不代表异常。163 长连接空闲断连（Connection reset）后
    # 会自动重连，失败计数短暂为 1，但上次成功可能就在几分钟前——此时服务是健康的。
    # 真正的异常以「上次成功是否超过阈值」为准（上面已判定），只有久未成功才算异常。
    # 保留连续失败次数供面板展示，但不作为健康判定的否决条件。
    st["healthy"] = healthy
    st["reason"] = "" if healthy else reason
    st["check_interval"] = interval
    return st


def diagnose_imap() -> dict:
    """分阶段诊断 IMAP 连接，返回每一步结果，不影响退避/熔断状态。

    用于面板「诊断连接」按钮：把「连接→ID→登录→收件箱」拆开，
    明确失败在哪一步，并给出针对性建议（授权码错误 vs 限流 vs 网络）。
    """
    cfg = _get_setting_raw("imap_config") or {}
    if isinstance(cfg, dict) and "value" in cfg:
        cfg = cfg.get("value") or {}
    host = cfg.get("host") or config.IMAP_HOST
    port = int(cfg.get("port") or config.IMAP_PORT)
    user = cfg.get("user") or config.IMAP_USER
    password = cfg.get("password") or config.IMAP_PASSWORD
    use_ssl = bool(cfg.get("use_ssl", True))
    steps: list[dict] = []

    def step(name: str, ok: bool, detail: str) -> None:
        steps.append({"step": name, "ok": ok, "detail": detail[:300]})

    if not all([host, user, password]):
        step("配置检查", False, "host/user/password 未配置完整")
        return {"ok": False, "host": host, "port": port, "user": user, "use_ssl": use_ssl,
                "steps": steps, "suggestion": "请先在「通知中心」配置 IMAP 四项"}

    is_netease = any(host.endswith(s) for s in ("163.com", "126.com", "yeah.net", "188.com"))
    step("配置检查", True, f"host={host} port={port} ssl={use_ssl} user={user} 网易系={is_netease}")

    conn = None
    try:
        t0 = time.monotonic()
        try:
            conn = imaplib.IMAP4_SSL(host, port, timeout=30) if use_ssl else imaplib.IMAP4(host, port, timeout=30)
            step("TCP/SSL 连接", True, f"连接成功，耗时 {int((time.monotonic()-t0)*1000)}ms")
        except Exception as e:  # noqa: BLE001
            step("TCP/SSL 连接", False, f"{type(e).__name__}: {e}")
            return {"ok": False, "host": host, "port": port, "user": user, "use_ssl": use_ssl,
                    "steps": steps, "suggestion": "连接失败：检查 host/port/SSL 是否正确（163 IMAP SSL=993，QQ=993）"}

        if is_netease:
            try:
                imaplib.Commands.setdefault("ID", ("NONAUTH", "AUTH", "SELECTED"))
                typ, dat = conn._simple_command(
                    "ID", '("name" "cloudsentinel" "version" "1.0" "vendor" "personal" '
                          f'"support-email" "{user}")')
                step("IMAP ID（网易必需）", typ == "OK", f"typ={typ} {str(dat)[:120]}")
            except Exception as e:  # noqa: BLE001
                step("IMAP ID（网易必需）", False, f"{type(e).__name__}: {e}")

        try:
            conn.login(user, password)
            step("登录认证", True, "LOGIN 成功")
        except Exception as e:  # noqa: BLE001
            raw = str(e)
            step("登录认证", False, f"{type(e).__name__}: {raw}")
            if "Login error or password error" in raw or "Authentication failed" in raw:
                suggestion = (
                    "认证失败，两种可能：①授权码错误/过期——去邮箱设置重新生成授权码（163/QQ 是16位授权码，"
                    "不是登录密码），注意前后无空格；②163 短时限流——若之前刚成功过、授权码没改，"
                    "多为同一 IP 短时间重复登录被临时拒绝，等 5-10 分钟会自动恢复。"
                    "可用手机热点换 IP 验证：换 IP 后能登录=限流，仍失败=授权码问题。"
                )
            else:
                suggestion = "登录失败：按错误原文排查授权码与账号状态"
            return {"ok": False, "host": host, "port": port, "user": user, "use_ssl": use_ssl,
                    "steps": steps, "suggestion": suggestion}

        try:
            typ, dat = conn.select("INBOX", readonly=True)
            step("打开收件箱", typ == "OK", f"typ={typ} {str(dat)[:120]}")
        except Exception as e:  # noqa: BLE001
            step("打开收件箱", False, f"{type(e).__name__}: {e}")

        return {"ok": True, "host": host, "port": port, "user": user, "use_ssl": use_ssl,
                "steps": steps, "suggestion": "邮箱通道正常，可正常监控超支告警"}
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:  # noqa: BLE001
                pass


def _get_mail_interval() -> int:
    """读取面板可配的邮箱检查周期（秒）；未配置回退到环境变量默认值。"""
    raw = _get_setting_raw("mail_check_interval")
    if isinstance(raw, dict):
        raw = raw.get("value")
    try:
        val = int(raw)
    except (TypeError, ValueError):
        val = 0
    # 下限 60 秒（更快容易触发 163 限流），上限 24 小时
    if val < 60 or val > 86400:
        val = max(60, config.MAIL_CHECK_INTERVAL)
    return val


def _login(conn_factory, user: str, password: str):
    """IMAP 登录一次，绝不重试。

    参考 oracle-watch v6.13 的实战做法：163/QQ 把「同一 IP 短时间重复 LOGIN」
    视为暴力尝试并临时拒绝（表现为 LOGIN error or password error）。之前的
    _login_with_retry 失败后在 1.5s/3s 内连登 3 次，恰恰加重了限流。
    现在失败即抛出，交给上层退避 + 下一轮，用时间换稳定。
    """
    conn = conn_factory()
    try:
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
        return conn
    except Exception:
        try:
            conn.logout()
        except Exception:  # noqa: BLE001
            pass
        raise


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


_IMAP_MONTHS = ("", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _format_imap_date(dt: datetime) -> str:
    """生成不受系统 locale 影响的 IMAP 英文日期格式，例如 19-Dec-2026。"""
    return f"{dt.day:02d}-{_IMAP_MONTHS[dt.month]}-{dt.year}"


def _load_seen_uids(key: str) -> set[bytes]:
    """从数据库加载指定 IMAP 账号的已处理 UID 集合。"""
    raw = _get_setting_raw("mailwatch_seen_uids")
    if isinstance(raw, dict) and raw.get("key") == key:
        uids = raw.get("uids") or []
        return {str(u).encode("ascii", errors="ignore") for u in uids if str(u).strip()}
    return set()


def _save_seen_uids(key: str, seen: set[bytes]) -> None:
    """持久化最近 500 个已处理 UID，避免重连清空基线导致漏检告警邮件。"""
    def _uid_sort_key(b: bytes):
        s = b.decode("ascii", errors="ignore")
        return (0, int(s)) if s.isdigit() else (1, s)

    ordered = sorted(seen, key=_uid_sort_key)[-500:]
    payload = {"key": key, "uids": [u.decode("ascii", errors="ignore") for u in ordered]}
    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == "mailwatch_seen_uids").first()
        if row is None:
            db.add(Setting(key="mailwatch_seen_uids", value=payload))
        else:
            row.value = payload
        db.commit()
    finally:
        db.close()


def _body_of(msg) -> str:
    plain_texts = []
    html_texts = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype == "text/plain":
                payload = part.get_payload(decode=True)
                if payload:
                    plain_texts.append(payload.decode(
                        part.get_content_charset() or "utf-8", errors="ignore"))
            elif ctype == "text/html":
                payload = part.get_payload(decode=True)
                if payload:
                    html_texts.append(payload.decode(
                        part.get_content_charset() or "utf-8", errors="ignore"))
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            decoded = payload.decode(msg.get_content_charset() or "utf-8", errors="ignore")
            if msg.get_content_type() == "text/html":
                html_texts.append(decoded)
            else:
                plain_texts.append(decoded)
    if plain_texts:
        return "\n".join(plain_texts)[:20000]
    if html_texts:
        from bs4 import BeautifulSoup

        raw_html = "\n".join(html_texts)
        return BeautifulSoup(raw_html, "html.parser").get_text("\n", strip=True)[:20000]
    return ""


def check_mail() -> dict:
    """带并发锁与失败退避的邮箱扫描入口。"""
    global _skip_until
    now = time.monotonic()
    if now < _skip_until:
        remain = int(_skip_until - now)
        # 退避只是「本轮跳过」，不是需要告警的事件。状态照常更新供面板显示，
        # 但不写事件流——否则每轮「失败→退避→失败」交替会把 status 在 error/backoff
        # 之间来回切，_status_emit 的去重键失效，导致每轮刷两条事件。
        _status.update(last_status="backoff", backoff_until=datetime.now() + timedelta(seconds=remain),
                       last_message=f"退避中，剩余 {remain} 秒")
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


def _ensure_session(host: str, port: int, user: str, password: str, use_ssl: bool, key: str):
    """返回可用的持久 IMAP 连接；必要时登录（配置变化/连接失效/超时）。

    长连接策略：只在首次、配置变化、连接断开或超过 SESSION_MAX_AGE 时重新 LOGIN，
    其余轮次复用同一连接，从根本上避免 163/QQ 的「短时间重复登录」限流。
    """
    global _consecutive_login_failures, _session_logged
    now = time.monotonic()
    conn = _session.get("conn")

    # 重连冷却：上次登录失败后至少等 60 秒，避免连续 LOGIN 触发风控
    if conn is None and now < _session.get("retry_after", 0):
        return None

    # 连接有效且未超时且配置未变 → 直接复用
    if conn is not None and _session.get("key") == key and (now - _session.get("connected_at", 0)) < SESSION_MAX_AGE:
        return conn

    # 需要（重）登录：先关旧连接
    if conn is not None:
        _close_session()

    def _factory():
        return imaplib.IMAP4_SSL(host, port, timeout=30) if use_ssl else imaplib.IMAP4(host, port, timeout=30)

    new_conn = _login(_factory, user, password)  # 单次登录，失败即抛
    _session["conn"] = new_conn
    _session["key"] = key
    # 从数据库恢复已处理 UID；仅在账号首次接入（无持久化记录）时才建立基线，
    # 防止 25 分钟主动重连或空闲断连期间到达的超支邮件被当作历史邮件跳过。
    _session["seen_uids"] = _load_seen_uids(key)
    _session["connected_at"] = now
    _session["retry_after"] = 0.0
    _consecutive_login_failures = 0  # 重连成功，清零失败计数
    # 连接建立/恢复只写事件流一次（进程内首次），后续 163 空闲断连重连不再刷屏。
    # 状态卡（get_status）始终反映最新连接状态，面板随时可看，不依赖事件流。
    if not _session_logged:
        emit("info", f"邮箱长连接已建立（{host}），后续用 NOOP 保活，不再每分钟登录", provider="mailwatch")
        _session_logged = True
    return new_conn


def _check_mail_unlocked() -> dict:
    """执行一次邮箱扫描。命中超支邮件则调用 breaker.trip()。

    防误触发三重校验（参考 oracle-watch 实战设计）：
      1. 发件人域名白名单（默认 oracle.com / oraclecloud.com，可配）
      2. 关键词命中（主题或正文）
      3. 可选暗号 TRIGGER_TOKEN（配了则必须命中，防止伪造邮件）
    """
    global _consecutive_login_failures, _skip_until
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
    key = f"{host}|{port}|{use_ssl}|{user}"
    try:
        conn = _ensure_session(host, port, user, password, use_ssl, key)
        if conn is None:  # 处于重连冷却期
            remain = int(_session["retry_after"] - time.monotonic())
            _status.update(last_status="backoff", last_message=f"重连冷却中，剩余 {remain} 秒")
            return {"status": "skipped", "reason": "reconnect_cooldown", "remain_sec": max(remain, 0)}

        # NOOP 探活（长连接保活）；连接失效由 _ensure_session 已处理
        conn.noop()
        _consecutive_login_failures = 0  # 连接可用即清零

        # 只读选中收件箱，并使用 UID 命令避免删信导致消息序列号错位
        conn.select("INBOX", readonly=True)
        since = _format_imap_date(datetime.now() - timedelta(days=lookback_days))
        typ, data = conn.uid("search", None, f"(SINCE {since})")
        ids = data[0].split() if data and data[0] else []

        # 只处理「本次新出现」的 UID；仅首次接入（无持久化 UID 记录）建立基线。
        seen: set[bytes] = _session["seen_uids"]
        first_run = not seen
        if first_run:
            seen.update(ids)
            _save_seen_uids(key, seen)
            _status.update(last_status="ok", last_success=datetime.now(),
                           last_message=f"已建立邮件基线（{len(ids)} 封），历史邮件不触发", scanned=0)
            return {"status": "ok", "scanned": 0, "baseline": True}

        new_ids = [mid for mid in ids if mid not in seen]
        scanned = 0
        matched = []
        for mid in new_ids[-100:]:  # 最多处理最近 100 封新邮件
            seen.add(mid)  # 无论是否命中都标记，避免重复处理
            typ, msg_data = conn.uid("fetch", mid, "(RFC822)")
            if not msg_data or not msg_data[0] or not isinstance(msg_data[0], tuple):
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

        if new_ids:
            _save_seen_uids(key, seen)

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
        msg_ok = f"邮箱扫描完成：{len(new_ids)} 封新邮件，无超支告警"
        _status.update(last_status="ok", last_success=datetime.now(), last_message=msg_ok, scanned=scanned,
                       backoff_until=None)
        _status_emit("ok", msg_ok)  # 内建去重：仅状态变化时 emit
        return {"status": "ok", "scanned": scanned, "matched": [], "new_mails": len(new_ids)}
    except Exception as exc:  # noqa: BLE001
        # 连接失效/NOOP 失败：丢弃会话，下次重登（不是每分钟都登，所以不会触发限流）
        _close_session()
        _consecutive_login_failures += 1
        interval = _get_mail_interval()
        skip_rounds = min(2 ** (_consecutive_login_failures - 1), 4)  # 长连接下封顶 4 轮
        backoff_sec = skip_rounds * interval
        _skip_until = time.monotonic() + backoff_sec
        _session["retry_after"] = time.monotonic() + 60  # 重连至少间隔 60 秒，避免连续 LOGIN
        raw = str(exc)
        # 长连接被服务端空闲断开（Connection reset / EOF）是预期现象，自动重连即可，
        # 用中性措辞避免用户误以为监控故障；真正需要关注的是连续重连失败。
        idle_disconnect = any(k in raw.lower() for k in (
            "connection reset", "connection closed", "eof", "bad file descriptor", "broken pipe",
        ))
        kind = "连接被服务端断开（空闲，将自动重连）" if idle_disconnect else "连接异常"
        fail_msg = (f"邮箱{kind}（第 {_consecutive_login_failures} 次，"
                    f"{backoff_sec // 60} 分钟后重试）：{raw[:160]}")
        _status.update(last_status="error", last_message=fail_msg,
                       backoff_until=datetime.now() + timedelta(seconds=backoff_sec))
        # 空闲断连（Connection reset）是 163 长连接的日常，会自动重连，只更新状态卡即可，
        # 不写事件流；仅当连续失败 ≥3 次（真连不上）才 emit，避免每 4 分钟刷屏。
        if not idle_disconnect or _consecutive_login_failures >= 3:
            _status_emit("error", fail_msg)
        return {"status": "error", "error": raw[:200], "backoff_rounds": skip_rounds}
