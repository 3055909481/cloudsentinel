"""费用币种换算：把 OCI 账单里查到的任意币种金额统一换算成美元。

熔断阈值 budget_limit 以美元计，OCI Usage API 在不同账号/区域下可能返回
非美元币种（currency 字段）。本模块负责按可配置汇率把金额折算成美元，
确保与阈值比较的口径一致。

汇率是「1 美元 = N 单位该币种」，所以换算成美元是 amount / rate。
汇率可在面板配置（Setting: fx_rates），不依赖外部汇率 API（iStoreOS 外网不稳）。
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from .models import Setting

# 默认汇率：1 USD = ? 单位本币。数值为静态参考值，用户可在面板调整。
DEFAULT_FX_RATES: dict[str, float] = {
    "USD": 1.0,
    "CNY": 7.2,
    "EUR": 0.92,
    "JPY": 150.0,
    "GBP": 0.79,
    "HKD": 7.8,
    "TWD": 32.0,
    "KRW": 1350.0,
    "SGD": 1.35,
    "AUD": 1.52,
    "CAD": 1.37,
}


def get_rates(db: Session) -> dict[str, float]:
    """读取汇率配置；老库缺设置时回退默认值。"""
    rates = dict(DEFAULT_FX_RATES)
    row = db.query(Setting).filter(Setting.key == "fx_rates").first()
    if row is not None and row.value:
        val = row.value
        if isinstance(val, dict) and "value" in val:  # 兼容页面保存格式
            val = val.get("value")
        if isinstance(val, dict):
            for k, v in val.items():
                try:
                    r = float(v)
                    if r > 0:
                        rates[str(k).upper()] = r
                except (TypeError, ValueError):
                    continue
    return rates


def to_usd(amount: float, currency: str, rates: dict[str, float]) -> float:
    """把金额换算成美元。未知币种按 1:1 处理并记录，避免误判为 0。"""
    cur = (currency or "USD").upper().strip()
    rate = rates.get(cur)
    if not rate or rate <= 0:
        return float(amount or 0)  # 未知币种无法换算，原样返回（保守）
    return float(amount or 0) / rate
