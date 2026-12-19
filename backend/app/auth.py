"""面板登录鉴权。

密码三级来源（优先级从高到低）：
  1. 数据库设置 admin_password（页面改密后写入）
  2. 环境变量 PANEL_PASSWORD
  3. 首次启动自动生成随机密码，写入 data/panel_password.txt 并打印到日志

Token：JWT HS256，payload 内包含当前密码指纹；改密后旧 token 立即失效。
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import config
from .database import SessionLocal
from .events import emit
from .models import Setting

ALGORITHM = "HS256"
TOKEN_TTL_HOURS = 24 * 7  # 7 天

_bearer = HTTPBearer(auto_error=False)


def _setting(key: str):
    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == key).first()
        return row.value if row else None
    finally:
        db.close()


def _set_setting(key: str, value) -> None:
    db = SessionLocal()
    try:
        row = db.query(Setting).filter(Setting.key == key).first()
        if row:
            row.value = value
        else:
            db.add(Setting(key=key, value=value))
        db.commit()
    finally:
        db.close()


def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"pbkdf2${salt}${dk.hex()}"


def _is_hashed_password(value: str) -> bool:
    return isinstance(value, str) and value.startswith("pbkdf2$") and value.count("$") == 2


def _check_password_match(plain: str, stored: str) -> bool:
    if _is_hashed_password(stored):
        _, salt, expected_hex = stored.split("$", 2)
        dk = hashlib.pbkdf2_hmac("sha256", plain.encode("utf-8"), salt.encode("utf-8"), 100_000)
        return secrets.compare_digest(dk.hex(), expected_hex)
    return secrets.compare_digest(str(plain), str(stored))


def get_password() -> str:
    # 1. 数据库（页面改密，可能是哈希或旧版明文）
    stored = _setting("admin_password")
    if isinstance(stored, str) and stored:
        return stored

    # 2. 环境变量
    if config.ADMIN_PASSWORD:
        return config.ADMIN_PASSWORD

    # 3. 自动生成随机密码
    pw_file = config.DATA_DIR / "panel_password.txt"
    if pw_file.exists():
        pw = pw_file.read_text(encoding="utf-8").strip()
        if pw:
            return pw
    pw = secrets.token_urlsafe(12)
    pw_file.write_text(pw + "\n", encoding="utf-8")
    # 仅打印到容器标准输出，绝不把明文初始密码写入 events 数据库
    print(f"[CloudSentinel] 面板未设置密码，已自动生成初始密码：{pw}（请查看 data/panel_password.txt，登录后尽快修改）", flush=True)
    emit("warning", "面板未设置密码，已自动生成初始密码并写入 data/panel_password.txt（请查看容器日志或该文件）", provider="auth")
    return pw


def _password_fp(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()[:16]


def _signing_key() -> str:
    # 用主控密钥派生，避免与凭证加密密钥直接使用同一值
    return hashlib.sha256(("auth:" + config.SECRET_KEY).encode("utf-8")).hexdigest()


def verify_password(password: str) -> bool:
    return _check_password_match(str(password), get_password())


def create_token() -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": "admin",
        "pwd": _password_fp(get_password()),
        "iat": now,
        "exp": now + timedelta(hours=TOKEN_TTL_HOURS),
    }
    return jwt.encode(payload, _signing_key(), algorithm=ALGORITHM)


def decode_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, _signing_key(), algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="登录已过期，请重新登录")
    # 改密后旧 token 立即失效
    if payload.get("sub") != "admin" or payload.get("pwd") != _password_fp(get_password()):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="密码已变更，请重新登录")
    return payload


def change_password(old: str, new: str) -> bool:
    if not verify_password(old):
        return False
    if not new or len(new) < 6:
        raise ValueError("新密码至少 6 位")
    _set_setting("admin_password", _hash_password(new))
    emit("warning", "面板密码已修改，所有设备需重新登录", provider="auth")
    return True


async def require_auth(request: Request, credentials: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> dict:
    """API 依赖：校验 Bearer token。

    兼容 EventSource（无法自定义请求头），允许通过 ?token= 传递 token。
    """
    token = None
    if credentials is not None:
        token = credentials.credentials
    elif request.query_params.get("token"):
        token = request.query_params.get("token")
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="未登录",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return decode_token(token)


def is_auth_enabled() -> bool:
    """当前是否启用鉴权（始终启用）。"""
    return True
