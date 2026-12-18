"""实例清单 API：聚合所有 Oracle 账号的云上实例，供面板「我的机器」展示。"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from ..database import get_db
from ..events import emit
from ..models import Account, Acquisition, SshKey
from ..providers.oracle import OracleProvider
from ..security import decrypt_json

router = APIRouter(prefix="/api/instances", tags=["instances"])


@router.get("")
def list_instances(db: Session = Depends(get_db)):
    """遍历启用的 Oracle 账号，列出实例并标注是否本面板抢占。

    单账号查询失败不影响其他账号；错误以行内 error 字段返回，便于面板提示。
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

    op = OracleProvider()
    result: list[dict] = []
    errors: list[dict] = []
    for acc in accounts:
        creds = decrypt_json(acc.credentials)
        if not creds.get("private_key"):
            errors.append({"account": acc.name, "error": "凭证缺少 private_key"})
            continue
        # 支持凭证里配多个 region（逗号分隔），默认单区域
        regions_raw = creds.get("regions") or creds.get("region") or ""
        if isinstance(regions_raw, list):
            regions = [str(r).strip() for r in regions_raw if str(r).strip()]
        else:
            regions = [r.strip() for r in str(regions_raw).replace(";", ",").split(",") if r.strip()]
        if not regions:
            regions = [None]  # None = 让 SDK 用凭证默认区域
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
                # 登录用户：Ubuntu 镜像默认 ubuntu；可按需改
                it["ssh_user"] = creds.get("ssh_user") or "ubuntu"
                # 关联抢占时自动生成的 SSH 密钥（从 acquisition.detail 取 id）
                key_id = None
                if acq:
                    detail = acq.get("detail") or {}
                    if isinstance(detail, dict):
                        key_id = detail.get("ssh_key_id")
                key_row = db.query(SshKey).filter(SshKey.id == key_id).first() if key_id else None
                it["ssh_key"] = {
                    "id": key_row.id,
                    "name": key_row.name,
                    "fingerprint": key_row.fingerprint,
                    "has_private": bool(key_row.private_key_enc),
                } if key_row else None
                result.append(it)

    # 先按创建时间倒序
    result.sort(key=lambda x: x.get("time_created") or "", reverse=True)
    # 再按「运行中优先」稳定排序（保持组内时间倒序）
    result.sort(key=lambda x: x.get("lifecycle_state") != "RUNNING")
    return {"instances": result, "errors": errors, "total": len(result)}
