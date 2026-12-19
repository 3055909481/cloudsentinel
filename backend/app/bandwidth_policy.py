"""流量阶梯策略：按可配门限执行 通知/断网/停机 操作。

配置存 Setting `bandwidth_policy`：
  {"levels": [
     {"pct": 70, "action": "notify"},
     {"pct": 85, "action": "notify"},
     {"pct": 90, "action": "cut_network"},
     {"pct": 95, "action": "stop"}
  ]}
action 取值：
  notify      - 发邮件 + 事件
  cut_network - 删除实例公网 IP（机器保住，IP 会变），每月 1 号自动恢复
  stop        - 停所有运行中实例（兜底）

去重：按自然月 + 已达最高档记录，仅当「档位上升」时执行，避免每小时重复操作。
DRY_RUN：只记录事件，不真实断网/停机。
"""
from __future__ import annotations

from datetime import datetime

from . import notifier
from .database import SessionLocal
from .events import emit
from .models import Account, Setting
from .security import decrypt_json

DEFAULT_POLICY = {"levels": [
    {"pct": 70, "action": "notify"},
    {"pct": 85, "action": "notify"},
    {"pct": 90, "action": "cut_network"},
    {"pct": 95, "action": "stop"},
]}
VALID_ACTIONS = ("notify", "cut_network", "stop")


def get_policy(db) -> dict:
    row = db.query(Setting).filter(Setting.key == "bandwidth_policy").first()
    if not row or not row.value:
        return DEFAULT_POLICY
    if isinstance(row.value, dict) and "levels" in row.value:
        val = row.value
    elif isinstance(row.value, dict) and "value" in row.value:
        val = row.value.get("value")
    else:
        val = row.value
    if not isinstance(val, dict) or "levels" not in val:
        return DEFAULT_POLICY
    levels = []
    for item in val["levels"]:
        try:
            pct = int(item.get("pct"))
            action = str(item.get("action", "notify"))
            if 0 < pct < 100 and action in VALID_ACTIONS:
                levels.append({"pct": pct, "action": action})
        except (TypeError, ValueError, AttributeError):
            continue
    levels.sort(key=lambda x: x["pct"])
    return {"levels": levels} if levels else DEFAULT_POLICY


def set_policy(db, levels: list[dict]) -> dict:
    clean = []
    for item in levels:
        try:
            pct = int(item.get("pct"))
            action = str(item.get("action", "notify"))
            if 0 < pct < 100 and action in VALID_ACTIONS:
                clean.append({"pct": pct, "action": action})
        except (TypeError, ValueError, AttributeError):
            continue
    clean.sort(key=lambda x: x["pct"])
    policy = {"levels": clean}
    row = db.query(Setting).filter(Setting.key == "bandwidth_policy").first()
    if row is None:
        db.add(Setting(key="bandwidth_policy", value={"value": policy}))
    else:
        row.value = {"value": policy}
    db.commit()
    return policy


def dry_run(db) -> bool:
    from .breaker import is_dry_run

    return is_dry_run(db)


def evaluate(pct: float, used_gb: float, quota_gb: float, bw: dict) -> dict:
    """按当前用量评估并执行阶梯动作。返回本次执行摘要。"""
    db = SessionLocal()
    try:
        policy = get_policy(db)
        month = datetime.now().strftime("%Y-%m")
        state_row = db.query(Setting).filter(Setting.key == "bandwidth_policy_state").first()
        state = state_row.value if state_row and isinstance(state_row.value, dict) else {}
        last_level = state.get("level", 0) if state.get("month") == month else 0

        # 找到当前应触发的最高档
        target = None
        for lv in policy["levels"]:
            if pct >= lv["pct"]:
                target = lv
        target_pct = target["pct"] if target else 0
        result: dict = {"pct": pct, "action": "none", "level": target_pct, "detail": {}}

        # 档位未上升（含首次低于所有档）→ 跳过
        if target_pct <= last_level:
            return result

        # 记录状态（先写，避免动作失败后反复重试刷屏；成功恢复靠每月重置）
        new_state = {"month": month, "level": target_pct}
        if state_row is None:
            db.add(Setting(key="bandwidth_policy_state", value=new_state))
        else:
            state_row.value = new_state
        db.commit()

        if target is None:
            return result

        action = target["action"]
        result["action"] = action
        msg = f"本月出站流量达 {pct}%（档位 {target_pct}%），已用 {used_gb} GB / {quota_gb} GB"
        is_dry = dry_run(db)

        if is_dry:
            emit("warning", f"[演练] 流量阶梯动作 {action}：{msg}", provider="bandwidth")
            result["detail"] = {"dry_run": True}
            return result

        if action == "notify":
            emit("warning", msg, provider="bandwidth")
            notifier.notify("【流量预警】云猎哨兵", msg)
        elif action == "cut_network":
            emit("danger", f"流量阶梯：执行断网（{msg}）", provider="bandwidth")
            saved_all = []
            accounts = db.query(Account).filter(Account.provider == "oracle", Account.enabled.is_(True)).all()
            from .providers.oracle import OracleProvider
            op = OracleProvider()
            for acc in accounts:
                creds = decrypt_json(acc.credentials)
                if not creds.get("private_key"):
                    continue
                r = op.cut_network(creds, account_id=acc.id)
                for item in r.get("saved", []):
                    item["account_id"] = acc.id
                    saved_all.append(item)
                if r.get("errors"):
                    emit("danger", f"断网部分失败 {acc.name}：{r['errors'][:2]}", provider="bandwidth")
            # 保存恢复信息
            srow = db.query(Setting).filter(Setting.key == "bandwidth_cut_state").first()
            payload = {"month": month, "saved": saved_all}
            if srow is None:
                db.add(Setting(key="bandwidth_cut_state", value=payload))
            else:
                srow.value = payload
            db.commit()
            result["detail"] = {"cut": len(saved_all)}
            notifier.notify("【流量断网】云猎哨兵", f"{msg}\n已断开 {len(saved_all)} 台实例的公网 IP，机器保持运行；每月 1 号自动恢复。")
        elif action == "stop":
            emit("danger", f"流量阶梯：执行停机（{msg}）", provider="bandwidth")
            from .breaker import stop_all_accounts
            stopped = stop_all_accounts()
            result["detail"] = {"stopped": stopped}
            notifier.notify("【流量停机】云猎哨兵", f"{msg}\n已停止 {stopped} 台实例。")
        return result
    finally:
        db.close()


def restore_network_if_new_month(force: bool = False) -> dict:
    """每月 1 号恢复上个月因流量断网而解绑的公网 IP；force=1 手动强制恢复。"""
    db = SessionLocal()
    try:
        month = datetime.now().strftime("%Y-%m")
        row = db.query(Setting).filter(Setting.key == "bandwidth_cut_state").first()
        if not row or not row.value:
            return {"ok": True, "skipped": "no_state"}
        val = row.value
        if not force and val.get("month") == month:
            return {"ok": True, "skipped": "same_month"}
        saved = val.get("saved", [])
        if not saved:
            return {"ok": True, "skipped": "empty"}
        from .providers.oracle import OracleProvider
        op = OracleProvider()
        accounts = db.query(Account).filter(Account.provider == "oracle", Account.enabled.is_(True)).all()
        acc_by_id = {acc.id: acc for acc in accounts}
        by_account: dict[int | None, list[dict]] = {}
        for item in saved:
            aid = item.get("account_id")
            by_account.setdefault(aid, []).append(item)

        restored = []
        errors = []
        restored_pip_ids: set[str] = set()

        for aid, items in by_account.items():
            target_accs = [acc_by_id[aid]] if aid in acc_by_id else (accounts if aid is None else [])
            if not target_accs:
                errors.append({"account_id": aid, "error": "对应 Oracle 账号不存在或已停用"})
                continue
            for acc in target_accs:
                creds = decrypt_json(acc.credentials)
                if not creds.get("private_key"):
                    continue
                pending = [it for it in items if it.get("private_ip_id") not in restored_pip_ids]
                if not pending:
                    break
                r = op.restore_network(creds, pending)
                restored.extend(r.get("restored", []))
                errors.extend(r.get("errors", []))
                restored_pip_ids.update(r.get("restored_ids", []))

        remaining = [it for it in saved if it.get("private_ip_id") not in restored_pip_ids]
        row.value = {"month": month if not remaining else val.get("month", month), "saved": remaining}
        db.commit()
        if restored:
            emit("success", f"流量网络恢复：本月已重新分配 {len(restored)} 个公网 IP", provider="bandwidth")
        if remaining:
            emit("warning", f"流量网络恢复：仍有 {len(remaining)} 台实例未恢复，已保留待重试", provider="bandwidth")
        return {"ok": len(remaining) == 0, "restored": len(restored), "remaining": len(remaining), "errors": errors}
    except Exception as exc:  # noqa: BLE001
        emit("danger", f"流量网络恢复失败：{str(exc)[:200]}", provider="bandwidth")
        return {"ok": False, "error": str(exc)[:200]}
    finally:
        db.close()
