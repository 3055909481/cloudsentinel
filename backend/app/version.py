"""版本信息。

优先读环境变量 APP_VERSION（由镜像构建时注入 git tag），
本地开发未设置时回退到默认值。
"""
import os

__version__ = os.getenv("APP_VERSION", "1.2.1")
