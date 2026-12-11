"""农田托管调度台 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.routers import business, resource
from app.cutover.router import legacy_router as cutover_legacy_router
from app.cutover.router import router as cutover_router
from app.store import store

app = FastAPI(title="农田托管调度台", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪。"""
    return {"ok": True, "app": settings.app_name, "modules": len(store.module_names())}


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


# 固定前缀/跨模块/切换域路由必须先于 /api/{module}/{entry_id} 动态资源路由注册，
# 否则两段式固定路径（如 /api/business/change-hold-plan、/api/cutover/status）
# 会被动态路由按 entry_id:int 抢先匹配成 422。
app.include_router(cutover_router)
app.include_router(cutover_legacy_router)
app.include_router(business.router)
app.include_router(resource.router)
