"""DMIT 特价机 Provider。

DMIT 使用定制 WHMCS（dmit_cart_2020），裸连常遇 403 / Cloudflare 质询。
默认使用浏览器渲染模式；支持隐藏特殊套餐（MALIBU/WEE/CORONA/PalmSpring 等）
的库存监控与自动锁单（生成待付账单，不自动付款）。
"""
from __future__ import annotations

from typing import Any

from ..models import Account, Task
from .base import AttemptResult, SpecOption
from .whmcs import WHMCSProvider

DMIT_PLANS = [
    "HKG.T1.WEE", "HK EB WEEv2", "MALIBU", "CORONA", "PalmSpring",
    "Irvine", "WEE", "LAX.T1", "NGT.T1",
]


class DMITProvider(WHMCSProvider):
    type = "dmit"
    label = "DMIT · 特价机 / 隐藏套餐"
    default_interval = 60

    def spec_options(self) -> list[SpecOption]:
        return [SpecOption(p, p) for p in DMIT_PLANS]

    def config_fields(self) -> list[dict[str, Any]]:
        fields = super().config_fields()
        for f in fields:
            if f["key"] == "mode":
                f["default"] = "browser"
            if f["key"] == "url":
                f["placeholder"] = "https://www.dmit.io/cart.php?a=add&pid=XXX"
        fields.append({
            "key": "plan", "label": "目标套餐（用于通知展示）", "type": "select",
            "options": [{"value": p, "label": p} for p in DMIT_PLANS],
        })
        return fields

    def validate(self, config: dict[str, Any]) -> tuple[bool, str]:
        url = config.get("url", "")
        if "dmit" not in url.lower() and not url.startswith("http"):
            return False, "请填写 DMIT 商品页 URL"
        if "dmit" not in url.lower():
            return False, "URL 看起来不是 dmit.io 域名，请确认"
        return True, ""

    def attempt(self, task: Task, account: Account, credentials: dict[str, Any]) -> AttemptResult:
        # 强制浏览器模式应对 Cloudflare
        cfg = dict(task.config)
        if cfg.get("mode", "browser") == "http":
            cfg["mode"] = "browser"
        task.config = cfg
        result = super().attempt(task, account, credentials)
        if result.in_stock:
            plan = task.config.get("plan", "")
            result.message = f"DMIT {plan} 检测到有货 · {result.message}"
            result.detail["plan"] = plan
        return result
