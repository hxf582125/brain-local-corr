"""MCP 服务层：把本地相关性内核暴露为 MCP tools，供 agent 直接调用。

与 HTTP 层复用同一个 :class:`CorrelationService` 内核，不复制业务逻辑，
不直连平台以外的数据源。错误口径与 HTTP 层一致，只是以 dict 返回而不是
抛 HTTP 异常：

- ``BAD_REQUEST``：参数或业务校验失败；
- ``CACHE_NOT_READY``：本地缓存尚未同步或不完整；
- ``UPSTREAM_BRAIN``：上游 BRAIN 不可用。

传输方式默认 ``stdio``（agent 以子进程方式拉起本地调用），也可切换
``streamable-http`` / ``sse`` 供远程或容器场景接入。
"""

from __future__ import annotations

import logging
import time
from typing import Any, Literal

from mcp.server.context import ServerRequestContext
from mcp.server.mcpserver import MCPServer

from . import auth
from .config import AppConfig, load_config
from .logging_setup import configure as configure_logging
from .service import CorrelationService

_logger = logging.getLogger(__name__)

_SERVER_NAME = "brain-local-corr"
# 请求日志里值得一眼看到的入参字段（其余字段省略，避免把整份 PnL 打进日志）。
_LOG_PARAM_KEYS = ("alpha_id", "region", "value", "prod_corr", "refresh")
_INSTRUCTIONS = (
    "WorldQuant BRAIN 本地相关性检查服务。基于本地 MySQL 缓存计算 Alpha 的 "
    "Pool / Self 相关性与平台 PC 参考下界；只读写本能力依赖的两张缓存表，"
    "不读取他人 Alpha 详情。"
)


def _error(code: str, message: str) -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


def _map_exc(exc: Exception) -> dict[str, Any]:
    """把内核异常映射为与 HTTP 层一致的错误 dict。"""
    text = str(exc)
    if isinstance(exc, auth.UpstreamRateLimited):
        return _error("UPSTREAM_RATE_LIMITED", text)
    if isinstance(exc, ValueError):
        if "尚未同步" in text or "不完整" in text:
            return _error("CACHE_NOT_READY", text)
        return _error("BAD_REQUEST", text)
    if isinstance(exc, RuntimeError):
        if "尚未同步" in text or "不完整" in text:
            return _error("CACHE_NOT_READY", text)
        return _error("UPSTREAM_BRAIN", text)
    return _error("UPSTREAM_BRAIN", text)


def _summarize_params(method: str, params: Any) -> str:
    """把一次请求的关键入参拼成单行摘要，避免把整份 PnL 打进日志。"""
    if not isinstance(params, dict):
        return ""
    if method == "tools/call":
        tool = params.get("name")
        raw_args = params.get("arguments")
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
        parts = [f"tool={tool}"]
        for key in _LOG_PARAM_KEYS:
            if key in args and args[key] is not None:
                parts.append(f"{key}={args[key]}")
        # PnL 只标注是否随请求传入，不打印内容。
        if "pnl" in args:
            parts.append(f"pnl={'inline' if args['pnl'] is not None else 'none'}")
        return " ".join(parts)
    return ""


async def _request_logging_middleware(
    ctx: ServerRequestContext, call_next
):
    """在请求进入 handler 前记录方法、工具名与关键入参，并带上耗时。"""
    started = time.perf_counter()
    summary = _summarize_params(ctx.method, ctx.params)
    try:
        result = await call_next(ctx)
    except Exception as exc:  # noqa: BLE001 - 记录后原样抛给上层错误处理
        elapsed = (time.perf_counter() - started) * 1000
        _logger.warning("[mcp] %s %s failed=%.0fms error=%s", ctx.method, summary, elapsed, exc)
        raise
    elapsed = (time.perf_counter() - started) * 1000
    _logger.info("[mcp] %s %s total=%.0fms", ctx.method, summary, elapsed)
    return result


def build_server(service: CorrelationService) -> MCPServer:
    """基于已构造的内核服务构建 MCP server，注册全部工具。"""
    server = MCPServer(
        _SERVER_NAME,
        instructions=_INSTRUCTIONS,
        middleware=[_request_logging_middleware],
    )

    @server.tool()
    def calculate_correlation(
        alpha_id: str, region: str, pnl: dict[str, Any] | None = None, include_local_pc: bool = True
    ) -> dict[str, Any]:
        """计算目标 Alpha 的本地相关性。

        目标 PnL 优先用传入值 / 本地缓存 / 进程内短期缓存，均缺失时才实时从
        BRAIN 拉取；4 年时间窗，Pool / Self 分组，下界按已知平台 PC 参考推算。

        Args:
            alpha_id: 目标 Alpha ID，非空。
            region: 地区码（如 USA、EUR、CHN），非空，内部转大写。
            pnl: 调用方已从平台取回的 PnL（``{"records": [[date, value], ...]}``），
                可省略。传入有效的完整日频序列时不回源，标为 downsampled 的抽样序列会被忽略。
            include_local_pc: 默认使用本地实测 PC 补充下界。与插件镜像对照时传 false。
                不影响 Pool 和 Self。

        Returns:
            ``{"pool", "self", "prod_lower_bound"}``：各项为 [-1, 1] 的相关性
            （保留 4 位小数），无有效样本时对应字段为 null；失败时返回
            ``{"error": {"code", "message"}}``。
        """
        try:
            return service.calculate(alpha_id, region, pnl, include_local_pc=include_local_pc)
        except Exception as exc:  # noqa: BLE001 - 边界统一转错误 dict
            return _map_exc(exc)

    @server.tool()
    def correlation_status() -> dict[str, Any]:
        """返回当前登录账号与各 region 已在内存加载的参考池状态。

        服务刚启动、尚未对任何 region 执行过计算时，``pools`` 为空对象。

        Returns:
            ``{"account", "pools"}``；``pools`` 按 region 分组，每组含
            ``alpha_count``、``reference_count``、``source``；失败时返回
            ``{"error": {"code", "message"}}``。
        """
        try:
            return service.status()
        except Exception as exc:  # noqa: BLE001
            return _map_exc(exc)

    @server.tool()
    def save_reference_pc(alpha_id: str, region: str, value: float) -> dict[str, Any]:
        """回写平台实测 PC 到本地缓存，后续可用作其他 Alpha 的下界参考。

        先在同一进程对相同地区和 Alpha 调用 ``calculate_correlation``。
        仅保留最近 256 个目标用于回写，找不到匹配 PnL 时返回 BAD_REQUEST。

        Args:
            alpha_id: 目标 Alpha ID，非空。
            region: 地区码，非空。
            value: 平台实测 PC，取值 [-1, 1]。

        Returns:
            ``{"ok", "alpha_id", "region", "value"}``；失败时返回
            ``{"error": {"code", "message"}}``。
        """
        try:
            service.save_pc(alpha_id, region, value)
            return {"ok": True, "alpha_id": alpha_id, "region": region, "value": value}
        except Exception as exc:  # noqa: BLE001
            return _map_exc(exc)

    @server.tool()
    def cache_submitted_alpha(
        alpha_id: str, prod_corr: float | None = None
    ) -> dict[str, Any]:
        """Alpha 提交成功后，把平台详情与 PnL 写入本地缓存及 ProdMemo 个人镜像。

        本地缓存是本写路径的权威；镜像写入失败不回滚本地缓存，原因放入
        ``mirror_warning``。

        Args:
            alpha_id: 已提交 Alpha ID，非空。
            prod_corr: 平台实测 PC；不传或无法解析时回退取详情
                ``metrics.prodCorrelation``；非有限值置 null，最终裁剪到 [-1, 1]。

        Returns:
            ``{"ok", "alpha_id", "region", "cached", "mirror_warning"}``；
            失败时返回 ``{"error": {"code", "message"}}``。
        """
        try:
            return service.cache_submitted(alpha_id, prod_corr)
        except Exception as exc:  # noqa: BLE001
            return _map_exc(exc)

    @server.tool()
    def sync_local_cache(refresh: bool = False) -> dict[str, Any]:
        """全量 / 增量同步本地缓存。

        分页拉取当前账号已提交 Alpha，把详情与 PnL 落库并发布同步清单；
        存在 PnL 下载失败时不发布新清单（保留旧清单与已落库数据供下次复用）。

        Args:
            refresh: ``false`` 增量，只补库中缺失 PnL；``true`` 全量，重新获取
                全部已提交 Alpha 的 PnL。

        Returns:
            ``{"ok", "synced", "refresh"}``；失败时返回
            ``{"error": {"code", "message"}}``。
        """
        try:
            return service.sync(refresh=refresh)
        except Exception as exc:  # noqa: BLE001
            return _map_exc(exc)

    return server


def run_mcp(
    config: AppConfig | None = None,
    transport: Literal["stdio", "sse", "streamable-http"] = "stdio",
    **kwargs: Any,
) -> None:
    """构造内核并启动 MCP server，退出前释放数据库连接。

    Args:
        config: 配置；缺省从环境变量 / ``.env`` 读取。
        transport: ``stdio``（默认，本地 agent 子进程）、``streamable-http``
            或 ``sse``。
        **kwargs: 透传给 ``MCPServer.run`` 的传输参数（如 ``host``、``port``、
            ``streamable_http_path``）。
    """
    config = config or load_config()
    configure_logging(config.log_level)
    service = CorrelationService(config)
    try:
        server = build_server(service)
        server.run(transport=transport, **kwargs)
    finally:
        service.close()
