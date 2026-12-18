"""登录鉴权 API。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import auth

router = APIRouter(prefix="/api/auth", tags=["auth"])


class LoginIn(BaseModel):
    password: str


class ChangePasswordIn(BaseModel):
    old_password: str
    new_password: str


@router.get("/status")
def auth_status():
    """前端启动时判断是否需要登录（本版本始终需要）。"""
    return {"required": True}


@router.post("/login")
def login(payload: LoginIn):
    if not auth.verify_password(payload.password):
        raise HTTPException(401, "密码错误")
    return {"token": auth.create_token(), "expires_hours": auth.TOKEN_TTL_HOURS}


@router.post("/change-password")
def change_password(payload: ChangePasswordIn, _=Depends(auth.require_auth)):
    try:
        ok = auth.change_password(payload.old_password, payload.new_password)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if not ok:
        raise HTTPException(400, "原密码错误")
    return {"ok": True, "token": auth.create_token()}
