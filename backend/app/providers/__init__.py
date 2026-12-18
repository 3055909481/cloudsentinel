"""Provider 插件包。

新增商家：继承 BaseProvider，实现 attempt/stop_all/spec_options，
然后在 registry.py 注册即可，主程序与前端零改动。
"""
from .base import AttemptResult, BaseProvider, Opportunity, SpecOption
from .registry import get_provider, list_providers, provider_meta

__all__ = [
    "AttemptResult",
    "BaseProvider",
    "Opportunity",
    "SpecOption",
    "get_provider",
    "list_providers",
    "provider_meta",
]
