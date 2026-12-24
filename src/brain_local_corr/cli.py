"""命令行入口：启动 HTTP 服务、MCP 服务，或直接执行一次缓存同步。"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Any

from .config import load_config
from .logging_setup import configure as configure_logging
from .service import CorrelationService


def _add_mcp_parser(sub) -> argparse.ArgumentParser:
    mcp_parser = sub.add_parser("mcp", help="以 MCP 服务暴露本地相关性工具（默认 stdio）")
    mcp_parser.add_argument(
        "--transport",
        choices=["stdio", "sse", "streamable-http"],
        default=None,
        help="MCP 传输方式，默认取 MCP_TRANSPORT 环境变量，再缺省为 stdio",
    )
    mcp_parser.add_argument("--host", default=None, help="监听地址，默认取 MCP_HOST 环境变量")
    mcp_parser.add_argument("--port", type=int, default=None, help="监听端口，默认取 MCP_PORT 环境变量")
    mcp_parser.add_argument(
        "--path",
        default=None,
        help="HTTP 传输路径，默认取 MCP_STREAMABLE_HTTP_PATH 环境变量（/mcp）",
    )
    return mcp_parser


def _mcp_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    transport = args.transport or os.getenv("MCP_TRANSPORT", "stdio").strip() or "stdio"
    kwargs: dict[str, Any] = {"transport": transport}
    if transport == "stdio":
        return kwargs

    host = args.host or os.getenv("MCP_HOST", "0.0.0.0")
    port = args.port or int(os.getenv("MCP_PORT", "8901") or "8901")
    kwargs["host"] = host
    kwargs["port"] = port
    if transport == "streamable-http":
        kwargs["streamable_http_path"] = args.path or os.getenv(
            "MCP_STREAMABLE_HTTP_PATH", "/mcp"
        )
    elif transport == "sse":
        kwargs["sse_path"] = args.path or os.getenv("MCP_SSE_PATH", "/sse")
    return kwargs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BRAIN 本地相关性服务")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="启动常驻 HTTP 服务（默认）")
    sync_parser = sub.add_parser("sync", help="执行一次本地缓存同步")
    sync_parser.add_argument("--refresh", action="store_true", help="重新获取当前账号全部 PnL")
    _add_mcp_parser(sub)

    args = parser.parse_args(argv)
    command = args.command or "serve"
    config = load_config()
    configure_logging(config.log_level)

    if command == "sync":
        service = CorrelationService(config)
        try:
            result = service.sync(refresh=args.refresh)
            print(result, flush=True)
            return 0
        except Exception as exc:
            print(f"同步失败：{exc}", file=sys.stderr, flush=True)
            return 1
        finally:
            service.close()

    if command == "mcp":
        from .mcp_server import run_mcp

        try:
            run_mcp(config, **_mcp_kwargs(args))
        except Exception as exc:
            print(f"MCP 服务启动失败：{exc}", file=sys.stderr, flush=True)
            return 1
        return 0

    import uvicorn

    from .api import create_app

    app = create_app(config)
    uvicorn.run(app, host=config.service_host, port=config.service_port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
