"""实例清单 API：聚合所有 Oracle 账号的云上实例，供面板「我的机器」展示。"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..database import get_db
from ..events import emit
from ..models import Account, Acquisition, SshKey, SshKeyBinding
from ..providers.oracle import OracleProvider
from ..security import decrypt_json
from ..sshkey import extract_public_keys, keys_equal

router = APIRouter(prefix="/api/instances", tags=["instances"])


def _key_out(row: SshKey) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "fingerprint": row.fingerprint,
        "public_key": row.public_key,
        "has_private": bool(row.private_key_enc),
    }


@router.get("")
def list_instances(db: Session = Depends(get_db)):
    """遍历启用的 Oracle 账号，列出实例并关联可用 SSH 密钥。

    密钥关联三条来源（合并去重）：
      1. 自动指纹匹配：实例 metadata.ssh_authorized_keys 与本地密钥公钥指纹比对；
      2. 本面板抢占时自动生成的密钥（acquisition.detail.ssh_key_id）；
      3. 手动绑定（SshKeyBinding，用于 metadata 读不到时兜底）。
    """
    accounts = db.query(Account).filter(
        Account.provider == "oracle", Account.enabled.is_(True)
    ).all()

    # 本地抢占记录：instance_id -> 记录信息
    local: dict[str, dict] = {}
    for acq in db.query(Acquisition).filter(Acquisition.provider == "oracle").all():
        if acq.identifier:
            local[acq.identifier] = {
                "task_id": acq.task_id,
                "won_at": acq.ts.isoformat(timespec="seconds") if acq.ts else "",
                "shape": acq.shape,
                "region": acq.region,
                "detail": acq.detail,
            }

    all_keys = db.query(SshKey).all()
    key_by_id = {k.id: k for k in all_keys}
    manual_bindings: dict[str, set[int]] = {}
    for b in db.query(SshKeyBinding).all():
        manual_bindings.setdefault(b.instance_id, set()).add(b.key_id)

    op = OracleProvider()
    result: list[dict] = []
    errors: list[dict] = []
    for acc in accounts:
        creds = decrypt_json(acc.credentials)
        if not creds.get("private_key"):
            errors.append({"account": acc.name, "error": "凭证缺少 private_key"})
            continue
        regions_raw = creds.get("regions") or creds.get("region") or ""
        if isinstance(regions_raw, list):
            regions = [str(r).strip() for r in regions_raw if str(r).strip()]
        else:
            regions = [r.strip() for r in str(regions_raw).replace(";", ",").split(",") if r.strip()]
        if not regions:
            regions = [None]
        for region in regions:
            try:
                items = op.list_instances(creds, region)
            except Exception as exc:  # noqa: BLE001
                errors.append({"account": acc.name, "region": region or "", "error": str(exc)[:200]})
                emit("warning", f"实例列表查询失败 {acc.name}/{region or '默认'}：{str(exc)[:150]}", provider="oracle")
                continue
            for it in items:
                it["account"] = acc.name
                it["account_id"] = acc.id
                acq = local.get(it["id"])
                it["acquired_by_panel"] = bool(acq)
                it["acquisition"] = acq
                it["ssh_user"] = creds.get("ssh_user") or "ubuntu"

                matched_ids: set[int] = set()
                # 1) 指纹自动匹配：实例注入的公钥 vs 本地密钥
                authorized = extract_public_keys(it.get("authorized_keys", ""))
                for pub in authorized:
                    for k in all_keys:
                        if keys_equal(pub, k.public_key):
                            matched_ids.add(k.id)
                # 2) 抢占时自动生成的密钥
                if acq:
                    detail = acq.get("detail") or {}
                    if isinstance(detail, dict) and detail.get("ssh_key_id"):
                        matched_ids.add(int(detail["ssh_key_id"]))
                # 3) 手动绑定
                matched_ids |= manual_bindings.get(it["id"], set())

                keys_out = [_key_out(key_by_id[k]) for k in matched_ids if k in key_by_id]
                it["ssh_keys"] = keys_out
                it["ssh_key"] = keys_out[0] if keys_out else None  # 兼容旧前端
                result.append(it)

    result.sort(key=lambda x: x.get("time_created") or "", reverse=True)
    result.sort(key=lambda x: x.get("lifecycle_state") != "RUNNING")
    return {"instances": result, "errors": errors, "total": len(result)}


@router.get("/bandwidth")
def bandwidth(db: Session = Depends(get_db)):
    """聚合所有 Oracle 账号本月公网出站流量（GB），账号级共享 10TB 免费额度。

    单账号查询失败不影响其他账号；错误以行内 error 返回。
    """
    accounts = db.query(Account).filter(
        Account.provider == "oracle", Account.enabled.is_(True)
    ).all()
    op = OracleProvider()
    per_account = []
    errors = []
    total_gb = 0.0
    quota = 10240.0
    reset_at = ""
    for acc in accounts:
        creds = decrypt_json(acc.credentials)
        if not creds.get("private_key"):
            errors.append({"account": acc.name, "error": "凭证缺少 private_key"})
            continue
        compartment = creds.get("compartment_ocid") or creds.get("tenancy_ocid")
        try:
            r = op.check_bandwidth(creds, compartment)
            if r.get("error"):
                errors.append({"account": acc.name, "error": r["error"]})
                continue
            per_account.append({"account": acc.name, **r})
            total_gb += r["used_gb"]
            if r.get("quota_gb"):
                quota = r["quota_gb"]
            if r.get("reset_at"):
                reset_at = r["reset_at"]
        except Exception as exc:  # noqa: BLE001
            errors.append({"account": acc.name, "error": str(exc)[:200]})
    return {
        "used_gb": round(total_gb, 2),
        "quota_gb": quota,
        "pct": round(total_gb / quota * 100, 4) if quota else 0.0,
        "reset_at": reset_at,
        "per_account": per_account,
        "errors": errors,
    }


@router.get("/bindings")
def list_bindings(db: Session = Depends(get_db)):
    """返回全部手动绑定关系，供密钥库展示。"""
    rows = db.query(SshKeyBinding).all()
    return [{"id": r.id, "key_id": r.key_id, "instance_id": r.instance_id,
             "account_id": r.account_id} for r in rows]


@router.post("/bind")
def bind_key(key_id: int, instance_id: str, account_id: int | None = None,
             db: Session = Depends(get_db)):
    """手动绑定密钥到实例（metadata 读不到公钥时的兜底）。"""
    if not db.query(SshKey).filter(SshKey.id == key_id).first():
        from fastapi import HTTPException
        raise HTTPException(404, "密钥不存在")
    exists = db.query(SshKeyBinding).filter(
        SshKeyBinding.key_id == key_id, SshKeyBinding.instance_id == instance_id
    ).first()
    if not exists:
        db.add(SshKeyBinding(key_id=key_id, instance_id=instance_id, account_id=account_id))
        db.commit()
    return {"ok": True}


@router.post("/unbind")
def unbind_key(key_id: int, instance_id: str, db: Session = Depends(get_db)):
    rows = db.query(SshKeyBinding).filter(
        SshKeyBinding.key_id == key_id, SshKeyBinding.instance_id == instance_id
    ).all()
    for r in rows:
        db.delete(r)
    db.commit()
    return {"ok": True}
