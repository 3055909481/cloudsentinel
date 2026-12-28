"""实例/流量/SSH 密钥 API。

实例列表与流量走后台缓存（每小时刷新），页面只读缓存不触发 OCI 调用；
手动刷新（force=1）才实时拉取并更新缓存。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from .. import cloudstate
from ..database import get_db
from ..models import SshKey, SshKeyBinding

router = APIRouter(prefix="/api/instances", tags=["instances"])


@router.get("")
def list_instances(force: bool = False, db: Session = Depends(get_db)):
    """实例列表。默认读缓存；force=1 实时拉取并更新缓存。"""
    if force:
        cloudstate.refresh_cache()
    return cloudstate.get_cached_instances(db)


@router.get("/bandwidth")
def bandwidth(force: bool = False, db: Session = Depends(get_db)):
    """本月流量。默认读缓存；force=1 实时拉取并更新缓存。"""
    if force:
        cloudstate.refresh_cache()
    return cloudstate.get_cached_bandwidth(db)


@router.get("/cache-status")
def cache_status(db: Session = Depends(get_db)):
    """缓存刷新间隔与上次刷新时间，供面板展示。"""
    inst = cloudstate._read_cache(db, "cloud_cache_instances") or {}
    bw = cloudstate._read_cache(db, "cloud_cache_bandwidth") or {}
    return {
        "interval_sec": cloudstate.get_interval(db),
        "instances_refreshed_at": inst.get("refreshed_at"),
        "bandwidth_refreshed_at": bw.get("refreshed_at"),
    }


@router.put("/cache-interval")
def set_cache_interval(payload: dict, db: Session = Depends(get_db)):
    """设置后台刷新间隔（秒，60~86400）。"""
    try:
        seconds = int(payload.get("seconds"))
    except (TypeError, ValueError):
        from fastapi import HTTPException
        raise HTTPException(400, "seconds 必须是整数")
    if not 60 <= seconds <= 86400:
        from fastapi import HTTPException
        raise HTTPException(400, "间隔需在 60~86400 秒之间")
    cloudstate.set_interval(db, seconds)
    # 立即重排调度器 job
    try:
        from ..engine import reschedule_cloud_job
        reschedule_cloud_job()
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "seconds": seconds}


@router.get("/bandwidth-policy")
def get_bandwidth_policy(db: Session = Depends(get_db)):
    """读取流量阶梯策略（门限 + 操作）。"""
    from .. import bandwidth_policy

    return bandwidth_policy.get_policy(db)


@router.put("/bandwidth-policy")
def put_bandwidth_policy(payload: dict, db: Session = Depends(get_db)):
    """保存流量阶梯策略。body: {"levels": [{"pct": 90, "action": "cut_network"}, ...]}"""
    from .. import bandwidth_policy

    levels = payload.get("levels", [])
    if not isinstance(levels, list):
        from fastapi import HTTPException
        raise HTTPException(400, "levels 必须是数组")
    return bandwidth_policy.set_policy(db, levels)


@router.post("/bandwidth-restore")
def bandwidth_restore():
    """手动恢复网络（重新分配上月断网解绑的公网 IP）。"""
    from .. import bandwidth_policy

    return bandwidth_policy.restore_network_if_new_month(force=True)


@router.get("/expandable")
def expandable_instances(db: Session = Depends(get_db)):
    """可扩容的 A1.Flex 实例列表（读缓存，供扩容任务下拉框选择）。"""
    rows = (cloudstate.get_cached_instances(db) or {}).get("instances") or []
    out = []
    for r in rows:
        if r.get("shape") != "VM.Standard.A1.Flex" or r.get("lifecycle_state") not in ("RUNNING", "STOPPED"):
            continue
        out.append({
            "id": r.get("id"),
            "name": r.get("display_name") or (r.get("id") or "")[-12:],
            "account_id": r.get("account_id"),
            "account": r.get("account") or "",
            "region": r.get("region") or "",
            "ocpu": r.get("ocpu"),
            "memory_gb": r.get("memory_gb"),
            "public_ip": r.get("public_ip") or "",
        })
    return out


@router.post("/resize")
def resize_instance(payload: dict, db: Session = Depends(get_db)):
    """扩容现有 Oracle A1.Flex 实例（不新建），带免费额度与主区域兜底。"""
    from fastapi import HTTPException
    from ..models import Account
    from ..providers.oracle import OracleProvider
    from ..security import decrypt_json

    try:
        account_id = int(payload.get("account_id"))
    except (TypeError, ValueError):
        raise HTTPException(400, "account_id 必须是整数")
    instance_id = str(payload.get("instance_id") or "").strip()
    if not instance_id:
        raise HTTPException(400, "缺少 instance_id")
    account = db.query(Account).filter(Account.id == account_id).first()
    if not account or account.provider != "oracle":
        raise HTTPException(404, "Oracle 账号不存在")
    res = OracleProvider().resize_instance(
        decrypt_json(account.credentials),
        instance_id,
        payload.get("region"),
        payload.get("ocpus"),
        payload.get("memory_in_gbs"),
        avoid_downtime=bool(payload.get("avoid_downtime")),
    )
    if not res.get("ok"):
        raise HTTPException(400, res.get("error") or "扩容失败")
    try:
        cloudstate.refresh_cache()
    except Exception:  # noqa: BLE001 缓存刷新失败不影响扩容结果
        pass
    return res


@router.get("/bindings")
def list_bindings(db: Session = Depends(get_db)):
    rows = db.query(SshKeyBinding).all()
    return [{"id": r.id, "key_id": r.key_id, "instance_id": r.instance_id,
             "account_id": r.account_id} for r in rows]


@router.post("/bind")
def bind_key(key_id: int, instance_id: str, account_id: int | None = None,
             db: Session = Depends(get_db)):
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
