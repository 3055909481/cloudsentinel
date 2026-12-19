"""搬瓦工（BandwagonHost）限量版抢购 Provider。

基于 WHMCSProvider 增强：默认附带常用循环优惠码（BWHCGLUKKB），
预设限量版套餐名称，适配 bwh81.net / bandwagonhost.com 购物车链接。
"""
from __future__ import annotations

from typing import Any

from ..models import Account, Task
from .base import AttemptResult, SpecOption
from .whmcs import WHMCSProvider

BWH_PLANS = [
    "THE PLAN",
    "MINIBOX",
    "MEGABOX",
    "BIGGERBOX",
    "DC6 CN2 GIA-E",
    "DC9 CN2 GIA",
    "HK CN2 GIA",
]


class BandwagonProvider(WHMCSProvider):
    type = "bandwagon"
    label = "搬瓦工 · BandwagonHost 限量版"
    default_interval = 60

    def spec_options(self) -> list[SpecOption]:
        return [SpecOption(p, p) for p in BWH_PLANS]

    def config_fields(self) -> list[dict[str, Any]]:
        fields = super().config_fields()
        for f in fields:
            if f["key"] == "url":
                f["placeholder"] = "https://bwh81.net/cart.php?a=add&pid=XXX"
            if f["key"] == "promocode":
                f["default"] = "BWHCGLUKKB"
        fields.append({
            "key": "plan",
            "label": "目标套餐（用于通知展示）",
            "type": "select",
            "options": [{"value": p, "label": p} for p in BWH_PLANS],
        })
        return fields

    def validate(self, config: dict[str, Any]) -> tuple[bool, str]:
        url = (config.get("url") or "").strip()
        if not url.startswith("http"):
            return False, "请填写有效的搬瓦工商品页 URL"
        low = url.lower()
        if "bwh" not in low and "bandwagonhost" not in low:
            return False, "URL 看起来不是搬瓦工域名（bwh81.net / bandwagonhost.com），请确认"
        return True, ""

    def attempt(self, task: Task, account: Account, credentials: dict[str, Any]) -> AttemptResult:
        result = super().attempt(task, account, credentials)
        plan = (task.config or {}).get("plan", "")
        if result.in_stock and plan:
            result.message = f"搬瓦工 {plan} · {result.message}"
            result.detail["plan"] = plan
        return result
