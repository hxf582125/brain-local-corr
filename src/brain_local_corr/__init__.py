"""brain-local-corr：BRAIN 本地相关性独立内核包 + HTTP 服务。"""

# service 通过 `from . import auth` 保留模块引用（便于测试 patch），与包入口构成静态循环；
# 运行时 auth 先于 service 加载，无实际循环依赖。
# pyright: reportImportCycles=false

from .algorithm import calculate
from .auth import UpstreamRateLimited, UpstreamUnavailable
from .config import AppConfig, load_config
from .models import CorrelationResult, Reference
from .service import CorrelationService

__all__ = [
    "calculate",
    "AppConfig",
    "load_config",
    "CorrelationResult",
    "Reference",
    "CorrelationService",
    "UpstreamUnavailable",
    "UpstreamRateLimited",
]
