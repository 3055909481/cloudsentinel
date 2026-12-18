"""SSH 密钥管理 API：上传、列出、下载私钥、删除。私钥始终加密存储。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import SshKey, SshKeyBinding
from ..security import encrypt
from ..sshkey import decrypt_private, fingerprint

router = APIRouter(prefix="/api/sshkeys", tags=["sshkeys"])


class KeyIn(BaseModel):
    name: str = ""
    public_key: str
    private_key: str = ""


def _to_out(row: SshKey) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "public_key": row.public_key,
        "fingerprint": row.fingerprint,
        "has_private": bool(row.private_key_enc),
        "created_at": row.created_at.isoformat(timespec="seconds") if row.created_at else "",
    }


@router.get("")
def list_keys(db: Session = Depends(get_db)):
    rows = db.query(SshKey).order_by(SshKey.id.desc()).all()
    return [_to_out(r) for r in rows]


@router.post("")
def upload_key(payload: KeyIn, db: Session = Depends(get_db)):
    pub = (payload.public_key or "").strip()
    if not pub:
        raise HTTPException(400, "公钥不能为空")
    priv = (payload.private_key or "").strip()
    row = SshKey(
        name=(payload.name or "").strip() or "imported-key",
        public_key=pub,
        private_key_enc=encrypt(priv) if priv else "",
        fingerprint=fingerprint(pub),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return _to_out(row)


@router.get("/{key_id}/private")
def download_private(key_id: int, db: Session = Depends(get_db)):
    """下载解密后的私钥（OpenSSH PEM）。浏览器端保存为文件。"""
    row = db.query(SshKey).filter(SshKey.id == key_id).first()
    if not row or not row.private_key_enc:
        raise HTTPException(404, "该密钥没有私钥")
    pem = decrypt_private(row.private_key_enc)
    if not pem:
        raise HTTPException(500, "私钥解密失败，请检查 PANEL_SECRET_KEY 是否变更")
    name = (row.name or "id_ed25519").replace("/", "_").replace("\\", "_")
    return PlainTextResponse(
        pem,
        headers={"Content-Disposition": f'attachment; filename="{name}.pem"'},
    )


@router.get("/{key_id}/public")
def download_public(key_id: int, db: Session = Depends(get_db)):
    row = db.query(SshKey).filter(SshKey.id == key_id).first()
    if not row:
        raise HTTPException(404, "密钥不存在")
    return PlainTextResponse(
        row.public_key,
        headers={"Content-Disposition": f'attachment; filename="{(row.name or "id_ed25519").replace("/", "_")}.pub"'},
    )


@router.delete("/{key_id}")
def delete_key(key_id: int, db: Session = Depends(get_db)):
    row = db.query(SshKey).filter(SshKey.id == key_id).first()
    if not row:
        raise HTTPException(404, "密钥不存在")
    # 清理该密钥的所有实例绑定
    for b in db.query(SshKeyBinding).filter(SshKeyBinding.key_id == key_id).all():
        db.delete(b)
    db.delete(row)
    db.commit()
    return {"ok": True}
