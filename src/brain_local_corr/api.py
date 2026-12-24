"""HTTP 接口层。

只暴露 JSON 接口，不带页面。错误统一为 `{"error": {"code", "message"}}`：
400 参数错误 / 409 缓存未同步 / 502 上游 BRAIN 不可用。
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field

from . import auth
from .config import AppConfig, load_config
from .service import CorrelationService


class CalculateRequest(BaseModel):
    alpha_id: str = Field(..., min_length=1)
    region: str = Field(..., min_length=1)
    # 调用方已从平台取回的 PnL（{"records": [[date, value], ...]}）；
    # 传入且序列有效时直接用于计算，不再回源，避免重复消耗账号配额。
    pnl: dict[str, Any] | None = Field(default=None)
    include_local_pc: bool = True


class SaveReferenceRequest(BaseModel):
    alpha_id: str = Field(..., min_length=1)
    region: str = Field(..., min_length=1)
    value: float


class CacheAlphaRequest(BaseModel):
    alpha_id: str = Field(..., min_length=1)
    prod_corr: float | None = None


class SyncRequest(BaseModel):
    refresh: bool = False


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"error": {"code": code, "message": message}})


def _map_exc(exc: Exception) -> HTTPException:
    text = str(exc)
    if isinstance(exc, auth.UpstreamRateLimited):
        return _error(502, "UPSTREAM_RATE_LIMITED", text)
    if isinstance(exc, ValueError):
        if "尚未同步" in text or "不完整" in text:
            return _error(409, "CACHE_NOT_READY", text)
        return _error(400, "BAD_REQUEST", text)
    if isinstance(exc, RuntimeError):
        if "尚未同步" in text or "不完整" in text:
            return _error(409, "CACHE_NOT_READY", text)
        return _error(502, "UPSTREAM_BRAIN", text)
    return _error(502, "UPSTREAM_BRAIN", text)


def create_app(config: AppConfig | None = None, service: CorrelationService | None = None) -> FastAPI:
    config = config or load_config()
    app = FastAPI(title="brain-local-corr", version="0.1.0")

    if service is None:
        service = CorrelationService(config)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok"}

    @app.get("/correlation/status")
    def status() -> dict[str, Any]:
        try:
            return service.status()
        except Exception as exc:
            raise _map_exc(exc)

    @app.post("/correlation/calculate")
    def calculate(request: CalculateRequest) -> dict[str, Any]:
        try:
            return service.calculate(request.alpha_id, request.region, request.pnl, include_local_pc=request.include_local_pc)
        except Exception as exc:
            raise _map_exc(exc)

    @app.post("/correlation/references/save")
    def save_reference(request: SaveReferenceRequest) -> dict[str, Any]:
        try:
            service.save_pc(request.alpha_id, request.region, request.value)
            return {"ok": True, "alpha_id": request.alpha_id, "region": request.region, "value": request.value}
        except Exception as exc:
            raise _map_exc(exc)

    @app.post("/correlation/alpha/cache")
    def cache_alpha(request: CacheAlphaRequest) -> dict[str, Any]:
        try:
            return service.cache_submitted(request.alpha_id, request.prod_corr)
        except Exception as exc:
            raise _map_exc(exc)

    @app.post("/correlation/sync")
    def sync(request: SyncRequest) -> dict[str, Any]:
        try:
            return service.sync(refresh=request.refresh)
        except Exception as exc:
            raise _map_exc(exc)

    @app.on_event("shutdown")
    def _shutdown() -> None:
        service.close()

    return app
