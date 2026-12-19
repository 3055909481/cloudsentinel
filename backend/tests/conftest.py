"""共享测试夹具：每个测试使用独立临时 SQLite 数据库并重置全局内存状态。"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

# 确保 `import app` 可直接解析
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

os.environ.setdefault("PANEL_SECRET_KEY", "test-secret-key-for-pytest")
os.environ.setdefault("PANEL_PASSWORD", "test-pass-123")

from app import config, database, engine as engine_mod, events, mailwatch  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture()
def temp_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """隔离 SQLite 数据库与 DATA_DIR，防止测试之间相互污染。"""
    db_path = tmp_path / "test.db"
    test_engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        pool_pre_ping=True,
    )
    TestSession = sessionmaker(bind=test_engine, autoflush=False, autocommit=False, expire_on_commit=False)

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(database, "engine", test_engine)
    monkeypatch.setattr(database, "SessionLocal", TestSession)
    monkeypatch.setattr(database, "DB_PATH", db_path)

    # 同步替换已缓存的 SessionLocal 引用
    for mod_name in (
        "app.auth",
        "app.breaker",
        "app.bandwidth_policy",
        "app.cloudstate",
        "app.engine",
        "app.events",
        "app.intel",
        "app.mailwatch",
        "app.notifier",
        "app.api.hooks",
    ):
        mod = sys.modules.get(mod_name)
        if mod is not None and hasattr(mod, "SessionLocal"):
            monkeypatch.setattr(mod, "SessionLocal", TestSession)

    # 清理内存状态
    events.bus.clear_buffer()
    engine_mod._job_base_intervals.clear()
    mailwatch._session.update({"conn": None, "key": "", "seen_uids": set(), "connected_at": 0.0, "retry_after": 0.0})
    mailwatch._skip_until = 0.0
    mailwatch._consecutive_login_failures = 0
    mailwatch._last_emitted_status = None

    database.init_db()
    yield TestSession
    test_engine.dispose()


@pytest.fixture()
def client(temp_db, monkeypatch: pytest.MonkeyPatch):
    """FastAPI TestClient（跳过调度器真实启动）。"""
    from fastapi.testclient import TestClient

    monkeypatch.setattr(engine_mod, "start", lambda: None)
    monkeypatch.setattr(engine_mod, "stop", lambda: None)
    with TestClient(app) as tc:
        yield tc


@pytest.fixture()
def auth_headers(client):
    resp = client.post("/api/auth/login", json={"password": os.environ["PANEL_PASSWORD"]})
    assert resp.status_code == 200
    token = resp.json()["token"]
    return {"Authorization": f"Bearer {token}"}
