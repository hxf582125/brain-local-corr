"""配置加载：从环境变量 / .env 读取数据库、账号与服务参数。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from urllib.parse import quote_plus

from dotenv import load_dotenv


@dataclass(frozen=True)
class DatabaseConfig:
    host: str
    port: int
    user: str
    password: str
    name: str
    pool_size: int = 5
    max_overflow: int = 10
    pool_timeout: int = 30

    def sqlalchemy_url(self) -> str:
        # 密码含 @、逗号、点等特殊字符时必须 URL 编码。
        password = quote_plus(self.password)
        return (
            f"mysql+pymysql://{self.user}:{password}"
            f"@{self.host}:{self.port}/{self.name}?charset=utf8mb4"
        )


@dataclass(frozen=True)
class BrainConfig:
    email: str
    password: str
    # 长驻会话主动重建间隔（秒）；到期前主动重新登录，不依赖被动 401/429 触发。
    # 0 或负数表示禁用主动 TTL，仅靠请求期刷新。
    session_ttl_seconds: int = 1800

    @property
    def configured(self) -> bool:
        return bool(self.email and self.password)


@dataclass(frozen=True)
class AppConfig:
    db: DatabaseConfig
    brain: BrainConfig
    service_host: str
    service_port: int
    log_level: str


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def load_config(env_file: str | None = None) -> AppConfig:
    load_dotenv(env_file)

    db = DatabaseConfig(
        host=_env("DB_HOST", "localhost"),
        port=int(_env("DB_PORT", "3306") or "3306"),
        user=_env("DB_USER", "root"),
        password=_env("DB_PASSWORD", ""),
        name=_env("DB_NAME", "brain_local"),
        pool_size=int(_env("DB_POOL_SIZE", "5") or "5"),
        max_overflow=int(_env("DB_POOL_MAX_OVERFLOW", "10") or "10"),
        pool_timeout=int(_env("DB_POOL_TIMEOUT", "30") or "30"),
    )
    brain = BrainConfig(
        email=_env("BRAIN_EMAIL"),
        password=_env("BRAIN_PASSWORD"),
        session_ttl_seconds=int(_env("BRAIN_SESSION_TTL_SECONDS", "1800") or "1800"),
    )
    return AppConfig(
        db=db,
        brain=brain,
        service_host=_env("SERVICE_HOST", "0.0.0.0"),
        service_port=int(_env("SERVICE_PORT", "8900") or "8900"),
        log_level=_env("LOG_LEVEL", "INFO").upper(),
    )
