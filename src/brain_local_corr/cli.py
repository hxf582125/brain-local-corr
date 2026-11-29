"""命令行入口：启动 HTTP 服务，或直接执行一次缓存同步。"""

from __future__ import annotations

import argparse
import sys

from .config import load_config
from .service import CorrelationService


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="BRAIN 本地相关性服务")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="启动常驻 HTTP 服务（默认）")
    sync_parser = sub.add_parser("sync", help="执行一次本地缓存同步")
    sync_parser.add_argument("--refresh", action="store_true", help="重新获取当前账号全部 PnL")

    args = parser.parse_args(argv)
    command = args.command or "serve"
    config = load_config()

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

    import uvicorn

    from .api import create_app

    app = create_app(config)
    uvicorn.run(app, host=config.service_host, port=config.service_port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
