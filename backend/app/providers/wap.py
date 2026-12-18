"""WAP / HiNet 商家 Provider。

WAP (wap.ac) 的低价台湾 IPv6 / HiNet 家宽 LXC 走 Proxmox 自助面板，
补货信息常先出现在商品页库存数字或 NodeSeek 情报帖。
本 Provider 复用 WHMCS 通用逻辑（页面变化检测），并支持 HiNet 换 IP 生态的
一个轻量钩子：检测到有货后可通过 webhook 触发换 IP / DDNS 脚本。
"""
from __future__ import annotations

from typing import Any

from ..models import Account, Task
from .base import AttemptResult, SpecOption
from .whmcs import WHMCSProvider

WAP_PLANS = [
    "TW 512 LXC IPv6 (HiNet)",
    "TW 1G LXC IPv6 (HiNet)",
    "WARP E5 VPS",
    "JP / SG / HK KVM",
]


class WAPProvider(WHMCSProvider):
    type = "wap"
    label = "WAP · HiNet / 台湾 IPv6"
    default_interval = 120

    def spec_options(self) -> list[SpecOption]:
        return [SpecOption(p, p) for p in WAP_PLANS]

    def config_fields(self) -> list[dict[str, Any]]:
        fields = super().config_fields()
        for f in fields:
            if f["key"] == "url":
                f["placeholder"] = "https://wap.ac/... 商品页或 NodeSeek 帖子 URL"
        fields.extend([
            {"key": "plan", "label": "目标机型", "type": "select",
             "options": [{"value": p, "label": p} for p in WAP_PLANS]},
            {"key": "on_stock_webhook", "label": "有货时触发的 Webhook（换IP/DDNS，可选）", "type": "text"},
        ])
        return fields

    def validate(self, config: dict[str, Any]) -> tuple[bool, str]:
        if not config.get("url", "").startswith("http"):
            return False, "请填写有效的商品页 URL"
        return True, ""

    def attempt(self, task: Task, account: Account, credentials: dict[str, Any]) -> AttemptResult:
        result = super().attempt(task, account, credentials)
        if result.in_stock:
            import httpx

            hook = task.config.get("on_stock_webhook")
            if hook:
                try:
                    httpx.post(hook, json={"event": "in_stock", "task": task.name}, timeout=10)
                    result.detail["webhook"] = "triggered"
                except Exception as exc:  # noqa: BLE001
                    result.detail["webhook"] = f"failed: {str(exc)[:100]}"
            result.message = f"WAP {task.config.get('plan', '')} 检测到有货 · {result.message}"
        return result
