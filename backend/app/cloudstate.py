"""云上状态缓存：实例列表 + 本月流量的后台刷新与读取。

设计：
- 后台调度器每小时调用 refresh_cache() 拉取一次，结果写入 Setting（JSON）。
- 面板页面只读缓存，不触发 OCI API 调用（避免进页面/轮询刷新）。
- 手动「刷新」按钮走 force=1，实时拉取并更新缓存。

缓存键：
  cloud_cache_instances  -> {"refreshed_at": iso, "data": {...}}
  cloud_cache_bandwidth  -> {"refreshed_at": iso, "data": {...}}
  cloud_cache_interval   -> 秒数（默认 3600）
"""
from __future__ import annotations

from datetime import datetime

from .database import SessionLocal
from .events import emit
from .models import Account, Acquisition, Setting, SshKey, SshKeyBinding
from .providers.oracle import OracleProvider
from .security import decrypt_json
from .sshkey import extract_public_keys, keys_equal

DEFAULT_INTERVAL = 3600  # 1 小时


def get_interval(db) -> int:
    """读取缓存刷新间隔（秒），非法值回退 3600。"""
    row = db.query(Setting).filter(Setting.key == "cloud_cache_interval").first()
    if not row or row.value is None:
        return DEFAULT_INTERVAL
    val = row.value.get("value") if isinstance(row.value, dict) else row.value
    try:
        n = int(val)
        return n if 60 <= n <= 86400 else DEFAULT_INTERVAL
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL


def set_interval(db, seconds: int) -> None:
    row = db.query(Setting).filter(Setting.key == "cloud_cache_interval").first()
    if row is None:
        db.add(Setting(key="cloud_cache_interval", value={"value": seconds}))
    else:
        row.value = {"value": seconds}
    db.commit()


def _key_out(row: SshKey) -> dict:
    return {
        "id": row.id, "name": row.name, "fingerprint": row.fingerprint,
        "public_key": row.public_key, "has_private": bool(row.private_key_enc),
    }


def fetch_instances(db) -> dict:
    """实时拉取所有 Oracle 账号实例并关联密钥（原 instances API 逻辑）。"""
    accounts = db.query(Account).filter(
        Account.provider == "oracle", Account.enabled.is_(True)
    ).all()

    local: dict[str, dict] = {}
    for acq in db.query(Acquisition).filter(Acquisition.provider == "oracle").all():
        if acq.identifier:
            local[acq.identifier] = {
                "task_id": acq.task_id,
                "won_at": acq.ts.isoformat(timespec="seconds") if acq.ts else "",
                "shape": acq.shape, "region": acq.region, "detail": acq.detail,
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
                for pub in extract_public_keys(it.get("authorized_keys", "")):
                    for k in all_keys:
                        if keys_equal(pub, k.public_key):
                            matched_ids.add(k.id)
                if acq:
                    detail = acq.get("detail") or {}
                    if isinstance(detail, dict) and detail.get("ssh_key_id"):
                        matched_ids.add(int(detail["ssh_key_id"]))
                matched_ids |= manual_bindings.get(it["id"], set())

                keys_out = [_key_out(key_by_id[k]) for k in matched_ids if k in key_by_id]
                it["ssh_keys"] = keys_out
                it["ssh_key"] = keys_out[0] if keys_out else None
                result.append(it)

    result.sort(key=lambda x: x.get("time_created") or "", reverse=True)
    result.sort(key=lambda x: x.get("lifecycle_state") != "RUNNING")
    return {"instances": result, "errors": errors, "total": len(result)}


def fetch_bandwidth(db) -> dict:
    """实时拉取所有 Oracle 账号本月出站流量（原 bandwidth API 逻辑）。"""
    accounts = db.query(Account).filter(
        Account.provider == "oracle", Account.enabled.is_(True)
    ).all()
    op = OracleProvider()
    per_account = []
    errors = []
    total_gb = 0.0
    total_quota = 0.0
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
            total_quota += float(r.get("quota_gb") or 10240.0)
            if r.get("reset_at"):
                reset_at = r["reset_at"]
        except Exception as exc:  # noqa: BLE001
            errors.append({"account": acc.name, "error": str(exc)[:200]})
    quota = total_quota if total_quota > 0 else 10240.0
    return {
        "used_gb": round(total_gb, 2), "quota_gb": quota,
        "pct": round(total_gb / quota * 100, 4) if quota else 0.0,
        "reset_at": reset_at, "per_account": per_account, "errors": errors,
    }


def _write_cache(db, key: str, data: dict) -> None:
    payload = {"refreshed_at": datetime.now().isoformat(timespec="seconds"), "data": data}
    row = db.query(Setting).filter(Setting.key == key).first()
    if row is None:
        db.add(Setting(key=key, value=payload))
    else:
        row.value = payload
    db.commit()


def _read_cache(db, key: str) -> dict | None:
    row = db.query(Setting).filter(Setting.key == key).first()
    if not row or not isinstance(row.value, dict):
        return None
    return row.value


def refresh_cache(force: bool = False) -> dict:
    """后台刷新实例+流量缓存，返回本次结果摘要。"""
    db = SessionLocal()
    try:
        errs = []
        inst = fetch_instances(db)
        bw = fetch_bandwidth(db)
        _write_cache(db, "cloud_cache_instances", inst)
        _write_cache(db, "cloud_cache_bandwidth", bw)
        # 流量阶梯：按可配 门限+操作 执行（notify/cut_network/stop），档位上升才触发
        from . import bandwidth_policy

        pct = bw.get("pct", 0)
        # 每月 1 号优先恢复上月断网解绑的公网 IP
        bandwidth_policy.restore_network_if_new_month()
        policy_result = bandwidth_policy.evaluate(pct, bw.get("used_gb", 0), bw.get("quota_gb", 10240), bw)
        if policy_result.get("action") != "none":
            emit("info", f"流量阶梯执行：{policy_result['action']}（档位 {policy_result['level']}%）", provider="bandwidth")
        return {"ok": True, "instances": inst["total"], "bandwidth_pct": pct, "errors": inst["errors"] + bw["errors"]}
    except Exception as exc:  # noqa: BLE001
        emit("danger", f"云状态缓存刷新失败：{str(exc)[:200]}", provider="system")
        return {"ok": False, "error": str(exc)[:200]}
    finally:
        db.close()


def get_cached_instances(db) -> dict:
    """读实例缓存；无缓存时实时拉一次（首次兜底）。"""
    cached = _read_cache(db, "cloud_cache_instances")
    if cached and "data" in cached:
        out = dict(cached["data"])
        out["refreshed_at"] = cached.get("refreshed_at")
        return out
    data = fetch_instances(db)
    _write_cache(db, "cloud_cache_instances", data)
    return {**data, "refreshed_at": datetime.now().isoformat(timespec="seconds")}


def get_cached_bandwidth(db) -> dict:
    """读流量缓存；无缓存时实时拉一次（首次兜底）。"""
    cached = _read_cache(db, "cloud_cache_bandwidth")
    if cached and "data" in cached:
        out = dict(cached["data"])
        out["refreshed_at"] = cached.get("refreshed_at")
        return out
    data = fetch_bandwidth(db)
    _write_cache(db, "cloud_cache_bandwidth", data)
    return {**data, "refreshed_at": datetime.now().isoformat(timespec="seconds")}
