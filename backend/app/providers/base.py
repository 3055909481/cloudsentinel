"""Provider 抽象基类：所有抢机器必须实现的统一接口。"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from ..models import Account, Task


@dataclass
class SpecOption:
    """可供前端渲染的规格选项。"""

    value: str
    label: str
    premium: bool = False  # 高规格（可能计费），需手动开启


@dataclass
class Opportunity:
    """一次探测到的可抢目标。"""

    key: str
    label: str
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class AttemptResult:
    """单次抢机尝试结果。

    kind 用于调度引擎决定退避策略：
      - rate_limit：命中 API 限流，需长冷却（15 分钟+）
      - fatal：认证/参数错误，需停止任务
      - capacity：库存不足，快速跳过本轮
      - unknown：其他失败
    """

    ok: bool
    won: bool = False
    in_stock: bool = False
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    acquisition: dict[str, Any] | None = None  # 抢到时写入 acquisitions 表
    kind: str = "unknown"  # rate_limit / fatal / capacity / unknown
    cooldown_sec: int = 0  # 建议冷却秒数，0 表示沿用默认间隔


class BaseProvider(ABC):
    type: str = "base"
    label: str = "基础 Provider"
    default_interval: int = 60

    @abstractmethod
    def spec_options(self) -> list[SpecOption]:
        """返回该 Provider 支持的规格/机型选项，供前端下拉框渲染。"""
        ...

    @abstractmethod
    def attempt(self, task: Task, account: Account, credentials: dict[str, Any]) -> AttemptResult:
        """执行一次抢机/探测。不得抛异常，异常需转化为 AttemptResult(ok=False)。"""
        ...

    @abstractmethod
    def stop_all(self, account: Account, credentials: dict[str, Any]) -> int:
        """熔断时停止该账号下所有实例，返回停止数量。"""
        ...

    def config_fields(self) -> list[dict[str, Any]]:
        """前端任务配置表单的字段描述（可选，默认空）。"""
        return []

    def validate(self, config: dict[str, Any]) -> tuple[bool, str]:
        """校验任务配置，返回 (是否通过, 错误信息)。"""
        return True, ""
