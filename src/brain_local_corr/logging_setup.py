"""统一日志配置。

目标：
1. 应用日志与 uvicorn 访问/错误日志都带日期时间，方便 docker logs 直接看时间。
2. 进程内只配置一次，避免重复添加 handler。

uvicorn 的 ``Config`` 在内部以 ``log_config=uvicorn.config.LOGGING_CONFIG``
（默认参数在定义时绑定到该对象）建配置，且 MCP 的 streamable-http 传输
不透传 ``log_config``。因此这里**原地**修改该字典的 formatter，等
``uvicorn.Config`` 构造时即可生效，无需改动其调用点。
"""

from __future__ import annotations

import logging
import sys

_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_configured = False


def configure(level: str | int = "INFO") -> None:
    """配置根 logger 与 uvicorn 日志格式；重复调用幂等。"""
    global _configured
    root = logging.getLogger()
    if not _configured:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(_LOG_FORMAT, _DATE_FORMAT))
        root.handlers.clear()
        root.addHandler(handler)
        _configured = True
    root.setLevel(level.upper() if isinstance(level, str) else level)
    _patch_uvicorn()


def _patch_uvicorn() -> None:
    try:
        from uvicorn.config import LOGGING_CONFIG
    except Exception:  # noqa: BLE001 - 未安装 uvicorn 时静默跳过（如纯 stdio 场景）
        return

    formatters = LOGGING_CONFIG.get("formatters", {})
    default = formatters.get("default")
    if default is not None:
        default["fmt"] = "%(asctime)s %(levelprefix)s %(message)s"
        default["datefmt"] = _DATE_FORMAT
        # 有 use_colors 时加时间戳会与颜色前缀冲突，统一关掉颜色。
        default.pop("use_colors", None)
    access = formatters.get("access")
    if access is not None:
        access["fmt"] = (
            '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" '
            "%(status_code)s"
        )
        access["datefmt"] = _DATE_FORMAT
