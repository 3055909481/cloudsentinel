"""Provider 注册表：所有 Provider 在此登记，前端通过 meta 接口拉取能力清单。"""
from __future__ import annotations

from typing import Type

from .bandwagon import BandwagonProvider
from .base import BaseProvider
from .dmit import DMITProvider
from .hetzner_auction import HetznerAuctionProvider
from .oracle import OracleProvider
from .wap import WAPProvider
from .whmcs import WHMCSProvider

_REGISTRY: dict[str, Type[BaseProvider]] = {
    OracleProvider.type: OracleProvider,
    DMITProvider.type: DMITProvider,
    BandwagonProvider.type: BandwagonProvider,
    WAPProvider.type: WAPProvider,
    HetznerAuctionProvider.type: HetznerAuctionProvider,
    WHMCSProvider.type: WHMCSProvider,
}


def list_providers() -> list[str]:
    return list(_REGISTRY.keys())


def get_provider(provider_type: str) -> BaseProvider:
    cls = _REGISTRY.get(provider_type)
    if cls is None:
        raise ValueError(f"未知 Provider：{provider_type}")
    return cls()


def provider_meta() -> list[dict]:
    """给前端的 Provider 能力描述，用于动态渲染任务配置表单。"""
    out = []
    for key, cls in _REGISTRY.items():
        inst = cls()
        out.append({
            "type": key,
            "label": inst.label,
            "default_interval": inst.default_interval,
            "spec_options": [s.__dict__ for s in inst.spec_options()],
            "config_fields": inst.config_fields(),
        })
    return out
