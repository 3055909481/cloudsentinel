"""ORM 数据模型。"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, Float, Integer, JSON, String, Text

from .database import Base


class Account(Base):
    """账号 / 凭证。凭证字段为加密后的密文。"""

    __tablename__ = "accounts"
    id = Column(Integer, primary_key=True, autoincrement=True)
    provider = Column(String(32), nullable=False, index=True)  # oracle / dmit / wap / whmcs
    name = Column(String(128), nullable=False)
    enabled = Column(Boolean, default=True)
    credentials = Column(Text, default="")  # 加密 JSON
    note = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.now)


class Task(Base):
    """抢机任务。config 为 Provider 专属配置 JSON。"""

    __tablename__ = "tasks"
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(128), nullable=False)
    provider = Column(String(32), nullable=False, index=True)
    account_id = Column(Integer, nullable=True)
    enabled = Column(Boolean, default=True)
    config = Column(JSON, default=dict)
    status = Column(String(32), default="idle")  # idle / running / won / error / paused
    interval_sec = Column(Integer, default=60)
    last_run = Column(DateTime, nullable=True)
    attempts = Column(Integer, default=0)
    wins = Column(Integer, default=0)
    errors = Column(Integer, default=0)
    last_error = Column(Text, default="")
    cooldown_until = Column(DateTime, nullable=True)  # 限流退避截止时间
    consecutive_rate_limits = Column(Integer, default=0)  # 连续限流次数
    created_at = Column(DateTime, default=datetime.now)


class TaskRun(Base):
    """单个任务的执行历史（每次尝试一条，自动轮询与手动都记录）。"""

    __tablename__ = "task_runs"
    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(DateTime, default=datetime.now, index=True)
    task_id = Column(Integer, nullable=False, index=True)
    trigger = Column(String(16), default="auto")  # auto / manual
    status = Column(String(32), default="skipped")  # 同 run_task_once 的 status
    kind = Column(String(32), default="")
    message = Column(Text, default="")
    detail = Column(JSON, default=dict)
    elapsed_ms = Column(Integer, default=0)
    ran = Column(Boolean, default=False)  # 是否真正调用了 provider


class Event(Base):
    """统一事件流。"""

    __tablename__ = "events"
    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(DateTime, default=datetime.now, index=True)
    level = Column(String(16), default="info")  # info / success / warning / danger
    task_id = Column(Integer, nullable=True)
    provider = Column(String(32), default="")
    message = Column(Text, default="")
    data = Column(JSON, default=dict)


class Acquisition(Base):
    """抢到的机器记录。"""

    __tablename__ = "acquisitions"
    id = Column(Integer, primary_key=True, autoincrement=True)
    ts = Column(DateTime, default=datetime.now, index=True)
    task_id = Column(Integer, nullable=True)
    provider = Column(String(32), default="")
    shape = Column(String(64), default="")
    region = Column(String(64), default="")
    identifier = Column(String(128), default="")
    detail = Column(JSON, default=dict)


class SshKey(Base):
    """SSH 密钥对：公钥明文 + 私钥密文（Fernet），用于登录抢到的机器。"""

    __tablename__ = "ssh_keys"
    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(128), default="")
    public_key = Column(Text, default="")       # OpenSSH 公钥，明文展示
    private_key_enc = Column(Text, default="")  # Fernet 密文，下载时解密
    fingerprint = Column(String(256), default="")
    created_at = Column(DateTime, default=datetime.now)


class SshKeyBinding(Base):
    """密钥与实例的绑定关系：一把公钥可注入多台机器，一台机器也可用多把钥匙。"""

    __tablename__ = "ssh_key_bindings"
    id = Column(Integer, primary_key=True, autoincrement=True)
    key_id = Column(Integer, nullable=False, index=True)
    instance_id = Column(String(128), nullable=False, index=True)  # OCI instance OCID
    account_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.now)


class BreakerState(Base):
    """全局熔断状态（单例，id=1）。"""

    __tablename__ = "breaker_state"
    id = Column(Integer, primary_key=True, autoincrement=True)
    armed = Column(Boolean, default=True)  # 是否布防
    tripped = Column(Boolean, default=False)  # 当前是否熔断
    tripped_at = Column(DateTime, nullable=True)
    reason = Column(Text, default="")
    dry_run = Column(Boolean, default=False)
    budget_limit = Column(Float, default=0.70)
    monthly_cost = Column(Float, default=0.0)
    last_budget_check = Column(DateTime, nullable=True)
    last_mail_check = Column(DateTime, nullable=True)


class Setting(Base):
    """通用键值设置，值为 JSON。"""

    __tablename__ = "settings"
    key = Column(String(64), primary_key=True)
    value = Column(JSON, default=dict)
