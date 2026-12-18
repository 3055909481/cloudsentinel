"""SQLAlchemy 数据库会话与基类的统一管理。"""
from __future__ import annotations

from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from .config import DB_PATH

engine = create_engine(
    f"sqlite:///{DB_PATH}",
    connect_args={"check_same_thread": False},
    pool_pre_ping=True,
)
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
    _seed_defaults()


def _seed_defaults() -> None:
    from .models import Setting, BreakerState

    db = SessionLocal()
    try:
        defaults = {
            "budget_limit": 0.70,
            "budget_currency": "USD",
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
            "imap_config": {},
            "smtp_config": {},
            "arm_allow_high_spec": False,
            "dry_run": False,
        }
        for key, val in defaults.items():
            if db.query(Setting).filter(Setting.key == key).first() is None:
                db.add(Setting(key=key, value=val))
        if db.query(BreakerState).first() is None:
            db.add(BreakerState())
        db.commit()
    finally:
        db.close()
