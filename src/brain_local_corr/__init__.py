"""brain-local-corr：BRAIN 本地相关性独立内核包 + HTTP 服务。"""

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
