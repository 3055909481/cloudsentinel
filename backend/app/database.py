"""SQLAlchemy 数据库会话与基类的统一管理。"""
from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import DB_PATH

engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False},
    pool_pre_ping=True,
)


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_conn, _connection_record) -> None:
    """启用 WAL 模式与忙等待超时，降低多线程调度并发写入时的锁冲突。"""
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


def get_db() -> Generator:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """建表并写入默认设置。"""
    from . import models  # noqa: F401  确保模型已注册

    Base.metadata.create_all(bind=engine)
    _migrate_columns()
    _seed_defaults()


def _migrate_columns() -> None:
    """轻量迁移：为旧库补新增列（create_all 不会改已存在的表）。"""
    wanted = {
        "tasks": {
            "cooldown_until": "DATETIME",
            "consecutive_rate_limits": "INTEGER DEFAULT 0",
        },
    }
    inspector = inspect(engine)
    existing_tables = inspector.get_table_names()
    with engine.begin() as conn:
        for table, columns in wanted.items():
            if table not in existing_tables:
                continue
            have = {c["name"] for c in inspector.get_columns(table)}
            for col, ddl in columns.items():
                if col not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))


def _seed_defaults() -> None:
    from .models import Setting, BreakerState

    db = SessionLocal()
    try:
        defaults = {
            "budget_limit": 0.70,
            "budget_currency": "USD",
            "fx_rates": {"USD": 1.0, "CNY": 7.2, "EUR": 0.92, "JPY": 150.0,
                         "GBP": 0.79, "HKD": 7.8, "TWD": 32.0},
            "breaker_keywords": [
                "budget exceeded",
                "budget alert",
                "payment required",
                "over budget",
                "预算已超",
                "超出预算",
                "超额通知",
                "费用警告",
            ],
            "notify_email": "",
            "notify_channels": {
                "telegram": {"enabled": False, "bot_token": "", "chat_id": "", "api_base": "https://api.telegram.org"},
                "bark": {"enabled": False, "url": "", "sound": "alarm", "group": "CloudSentinel"},
                "webhook": {"enabled": False, "url": "", "secret": "", "type": "generic"},
            },
            "intel_rss_feeds": [],
            "intel_hook_token": "",
            "imap_config": {},
            "smtp_config": {},
            "arm_allow_high_spec": False,
            "dry_run": False,
            # 邮箱检查周期（秒），面板可配。163/QQ 对登录频率敏感，默认 300 秒。
            "mail_check_interval": 300,
            # 预算告警区分处理：付费机器产生费用时是否自动停机（方案 B 开关）
            "stop_paid_on_budget": True,
            # 云状态（实例列表+流量）后台刷新间隔（秒）
            "cloud_cache_interval": 3600,
            # 流量预警阈值（百分比，逗号分隔，兼容旧配置）
            "bandwidth_warn_levels": [70, 85, 90, 95],
            # 流量阶梯策略（门限 + 操作）
            "bandwidth_policy": {"levels": [
                {"pct": 70, "action": "notify"},
                {"pct": 85, "action": "notify"},
                {"pct": 90, "action": "cut_network"},
                {"pct": 95, "action": "stop"},
            ]},
            # 预算区分停机冷却（秒，避免每轮重复停机）
            "budget_action_cooldown": 3600,
            # Oracle 限流退避：基础秒数 + 封顶秒数
            "rate_limit_base_sec": 900,
            "rate_limit_max_sec": 14400,
        }
        for key, val in defaults.items():
            if db.query(Setting).filter(Setting.key == key).first() is None:
                db.add(Setting(key=key, value=val))
        if db.query(BreakerState).first() is None:
            db.add(BreakerState())
        db.commit()
    finally:
        db.close()
