"""账号管理 API。凭证写入时加密，读取时脱敏。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Account
from ..schemas import AccountIn, AccountOut
from ..security import decrypt_json, encrypt_json, mask

router = APIRouter(prefix="/api/accounts", tags=["accounts"])


@router.get("", response_model=list[AccountOut])
def list_accounts(db: Session = Depends(get_db)):
    rows = db.query(Account).order_by(Account.id).all()
    out = []
    for r in rows:
        creds = decrypt_json(r.credentials)
        item = AccountOut.model_validate(r)
        item.credential_keys = list(creds.keys())
        out.append(item)
    return out


@router.post("", response_model=AccountOut)
def create_account(payload: AccountIn, db: Session = Depends(get_db)):
    row = Account(
        provider=payload.provider,
        name=payload.name,
        enabled=payload.enabled,
        credentials=encrypt_json(payload.credentials),
        note=payload.note,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


@router.put("/{account_id}", response_model=AccountOut)
def update_account(account_id: int, payload: AccountIn, db: Session = Depends(get_db)):
    row = db.query(Account).filter(Account.id == account_id).first()
    if not row:
        raise HTTPException(404, "账号不存在")
    row.provider = payload.provider
    row.name = payload.name
    row.enabled = payload.enabled
    row.note = payload.note
    if payload.credentials:
        row.credentials = encrypt_json(payload.credentials)
    db.commit()
    db.refresh(row)
    return row


@router.delete("/{account_id}")
def delete_account(account_id: int, db: Session = Depends(get_db)):
    row = db.query(Account).filter(Account.id == account_id).first()
    if not row:
        raise HTTPException(404, "账号不存在")
    db.delete(row)
    db.commit()
    return {"ok": True}


@router.get("/{account_id}/credentials")
def get_credentials(account_id: int, db: Session = Depends(get_db)):
    """返回脱敏后的凭证（用于编辑回显，值用掩码）。"""
    row = db.query(Account).filter(Account.id == account_id).first()
    if not row:
        raise HTTPException(404, "账号不存在")
    creds = decrypt_json(row.credentials)
    return {k: mask(str(v)) for k, v in creds.items()}
