"""FastAPI 应用入口：注册 API、托管前端静态文件、管理调度引擎生命周期。"""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import auth, config, database, engine, events
from .api import accounts, auth as auth_api, breaker, events as events_api, hooks, instances, settings, sshkeys, tasks
from .version import __version__


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_db()
    events.bus.set_loop(asyncio.get_running_loop())
    engine.start()
    events.emit("info", f"控制台已启动 v{__version__}", provider="system")
    yield
    engine.stop()


app = FastAPI(title="云猎哨兵 CloudSentinel", version=__version__, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 登录接口公开；外部补货 Webhook 自带 X-Hook-Token / Bearer 鉴权；其余 API 统一要求 Bearer token
app.include_router(auth_api.router)
app.include_router(hooks.router)

_protected = [Depends(auth.require_auth)]
app.include_router(tasks.router, dependencies=_protected)
app.include_router(accounts.router, dependencies=_protected)
app.include_router(breaker.router, dependencies=_protected)
app.include_router(events_api.router, dependencies=_protected)
app.include_router(settings.router, dependencies=_protected)
app.include_router(instances.router, dependencies=_protected)
app.include_router(sshkeys.router, dependencies=_protected)


@app.get("/api/health")
def health():
    return {"status": "ok", "version": __version__}


# 托管前端构建产物：若存在 static 目录则挂载，并让 SPA 路由回退到 index.html
if config.STATIC_DIR.exists():
    app.mount("/assets", StaticFiles(directory=config.STATIC_DIR / "assets"), name="assets") if (config.STATIC_DIR / "assets").exists() else None

    @app.get("/{full_path:path}")
    def spa(full_path: str):
        if full_path == "api" or full_path.startswith("api/"):
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        index = config.STATIC_DIR / "index.html"
        if index.exists():
            return FileResponse(index)
        return JSONResponse({"detail": "前端未构建"}, status_code=404)
else:
    @app.get("/")
    def root():
        return JSONResponse({
            "name": "云猎哨兵 CloudSentinel API",
            "version": __version__,
            "docs": "/docs",
            "message": "前端尚未构建，请在 frontend/ 目录运行 npm run build",
        })
