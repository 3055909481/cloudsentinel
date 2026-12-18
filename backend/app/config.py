"""全局配置与路径管理。

所有路径集中在 DATA_DIR 下，单容器只需要挂载一个目录即可持久化全部数据。
"""
from __future__ import annotations

import os
from pathlib import Path

# 容器内数据目录；本地开发可通过 DATA_DIR 覆盖
DATA_DIR = Path(os.getenv("DATA_DIR", str(Path(__file__).resolve().parents[2] / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = DATA_DIR / "panel.db"
STATIC_DIR = Path(__file__).resolve().parent / "static"

# 主控密钥：用于加密存储的账号凭证。生产环境务必通过环境变量注入。
SECRET_KEY = os.getenv("PANEL_SECRET_KEY", "dev-only-change-me-in-production")

# 面板登录密码（可选）。设置后所有 API 需要 Bearer Token。
ADMIN_PASSWORD = os.getenv("PANEL_PASSWORD", "")

# SMTP 邮件通道默认值（可在页面配置覆盖）
SMTP_HOST = os.getenv("SMTP_HOST", "")
SMTP_PORT = int(os.getenv("SMTP_PORT", "465"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM = os.getenv("SMTP_FROM", "")

# IMAP 监控默认值（可在页面配置覆盖）
IMAP_HOST = os.getenv("IMAP_HOST", "")
IMAP_PORT = int(os.getenv("IMAP_PORT", "993"))
IMAP_USER = os.getenv("IMAP_USER", "")
IMAP_PASSWORD = os.getenv("IMAP_PASSWORD", "")

# 全局调度默认间隔（秒）
DEFAULT_GRAB_INTERVAL = int(os.getenv("GRAB_INTERVAL", "60"))
BUDGET_CHECK_INTERVAL = int(os.getenv("BUDGET_CHECK_INTERVAL", "600"))
# 邮箱检查间隔兜底值：面板「预算与熔断」页可配（Setting: mail_check_interval），
# 未配置时才用此值。163/QQ 对登录频率敏感，默认拉长到 300 秒。
MAIL_CHECK_INTERVAL = int(os.getenv("MAIL_CHECK_INTERVAL", "300"))

# Oracle ARM 规格策略：默认只启用 2+12，3+18 / 4+24 需页面手动开启
ARM_ALLOW_HIGH_SPEC = os.getenv("ARM_ALLOW_HIGH_SPEC", "false").lower() == "true"

# 演练模式：熔断只发通知不真停机
DRY_RUN = os.getenv("DRY_RUN", "false").lower() == "true"
