"""内核服务：池缓存、相关性计算与三个写入口。

不绑定 HTTP，出入参只用普通数据结构，可供其他 Python 项目直接 import，
也由 HTTP 层包装。数据源只有 MySQL，不读取任何业务结果表。
"""

from __future__ import annotations

import math
import threading
import time

import requests

from . import auth
from .algorithm import calculate, _series
from .config import AppConfig
from .constants import ALPHA_DETAIL_PATH, API
from .repository import Repository

# 回源并发：限制同时在途的上游 PnL 请求数，避免多槽并发把账号小时配额打满。
_SOURCE_MAX_CONCURRENT = 1
# 限流熔断时长：回源撞 429 后，该 Alpha 在该时段内不再重复回源，直接走降级。
_CIRCUIT_TTL_SECONDS = 60.0


class CorrelationService:
    def __init__(
        self,
        config: AppConfig,
        session: requests.Session | None = None,
        refresh_session=None,
        log=None,
    ):
        self._config = config
        self._repo = Repository(config.db)
        self._external_session = session
        self._refresh_session = refresh_session
        self._log = log or (lambda message: print(message, flush=True))
        self._session: requests.Session | None = None
        # 自建会话的创建时刻（monotonic）；用于到期前主动重建，注入的外部会话不管生命周期。
        self._session_created_at: float | None = None
        self._account: str | None = None
        # region -> (alphas, pnls, references, source)
        self._pools: dict[str, tuple[dict, dict, list, str]] = {}
        self._last_target: dict | None = None
        # 保护上面几份共享可变状态；临界区只做内存读写，池加载/计算/IO 在锁外。
        self._lock = threading.RLock()
        # 每个 region 一把加载锁：同 region 冷加载单飞，避免并发重复跑大查询占满连接池。
        self._pool_locks: dict[str, threading.Lock] = {}
        # 回源并发闸门：同一时刻只允许一个上游 PnL 请求在途。
        self._source_semaphore = threading.Semaphore(_SOURCE_MAX_CONCURRENT)
        # 进程内短期缓存本次已取到的 PnL（不落库），一批内重复预检直接命中。
        self._pnl_cache: dict[str, dict] = {}
        # alpha_id -> 限流熔断截止时间（monotonic 秒），期间不再回源。
        self._circuit: dict[str, float] = {}

    # ---- 会话与账号 ----

    def _create_session_locked(self) -> requests.Session:
        if not self._config.brain.configured:
            raise RuntimeError("未提供 BRAIN 凭据，也未注入已登录会话")
        session = auth.create_session(self._config.brain.email, self._config.brain.password)
        if session is None:
            raise RuntimeError("BRAIN 登录失败")
        self._session_created_at = time.monotonic()
        return session

    def _session_expired_locked(self) -> bool:
        ttl = self._config.brain.session_ttl_seconds
        if ttl <= 0 or self._session_created_at is None:
            return False
        return time.monotonic() - self._session_created_at >= ttl

    def _get_session(self) -> requests.Session:
        if self._external_session is not None:
            return self._external_session
        with self._lock:
            if self._session is None:
                self._session = self._create_session_locked()
            elif self._session_expired_locked():
                self._log("BRAIN 会话达到 TTL，主动重建登录会话")
                self._session = self._create_session_locked()
            return self._session

    def _refresh(self) -> requests.Session | None:
        if self._refresh_session is not None:
            return self._refresh_session()
        if not self._config.brain.configured:
            return None
        with self._lock:
            self._session = auth.create_session(self._config.brain.email, self._config.brain.password)
            if self._session is not None:
                self._session_created_at = time.monotonic()
            return self._session

    def account(self) -> str:
        if self._account is None:
            with self._lock:
                if self._account is None:
                    self._account = auth.account_id(
                        self._get_session(), log=self._log, refresh_session=self._refresh
                    )
        return self._account

    def close(self) -> None:
        self._repo.close()

    # ---- 池加载 ----

    def _ensure_pool(self, region: str) -> tuple[dict, dict, list]:
        region = region.upper()
        with self._lock:
            if region in self._pools:
                alphas, pnls, references, _source = self._pools[region]
                return alphas, pnls, references
            region_lock = self._pool_locks.setdefault(region, threading.Lock())

        # 同 region 单飞：只有首个进入的线程查库加载，其余排队后直接复用内存池。
        with region_lock:
            with self._lock:
                if region in self._pools:
                    alphas, pnls, references, _source = self._pools[region]
                    return alphas, pnls, references

            account = self.account()
            alphas, pnls, references, personal_count, shared_count = self._repo.load_prodmemo_mysql(account, region)
            if pnls or references:
                # 平台实测 PC 的回写落在 local_correlation_cache，不在 ProdMemo 镜像里；
                # 这一路同样参与下界计算，漏掉会让参考池变小、下界被系统性低估。
                personal_refs = self._repo.load_personal_pc_references(account, region)
                references = references + personal_refs
                pool = (alphas, pnls, references, "prodmemo_mysql")
                self._log(
                    f"本地相关性使用 MySQL ProdMemo {region} 缓存: "
                    f"个人 Alpha {len(alphas)} 条，个人/共享 PC参考 {personal_count}/{shared_count} 条，"
                    f"补充本地缓存个人 PC参考 {len(personal_refs)} 条"
                )
            else:
                self._repo.ensure_schema()
                alphas, pnls, references = self._repo.load_local_cache(account)
                pool = (alphas, pnls, references, "local_correlation_cache")
                self._log(f"本地相关性缓存: 已提交 Alpha {len(alphas)} 条，PC参考 {len(references)} 条")

            with self._lock:
                self._pools[region] = pool
            alphas, pnls, references, _source = pool
            return alphas, pnls, references

    # ---- 读：计算 ----

    @staticmethod
    def _valid_pnl(data) -> bool:
        return isinstance(data, dict) and len(_series(data)) >= 2

    def _check_circuit(self, alpha_id: str) -> None:
        until = self._circuit.get(alpha_id)
        if until is None:
            return
        if time.monotonic() < until:
            raise auth.UpstreamRateLimited(f"{alpha_id} 处于限流冷却期，稍后重试")
        self._circuit.pop(alpha_id, None)

    def calculate(self, alpha_id: str, region: str, pnl: dict | None = None) -> dict:
        region_norm = region.upper()
        started = time.perf_counter()

        pool_cached = region_norm in self._pools
        pool_start = time.perf_counter()
        alphas, pnls, references = self._ensure_pool(region_norm)
        pool_load_ms = (time.perf_counter() - pool_start) * 1000

        target = None
        target_source = "local"
        if self._valid_pnl(pnl):
            target = pnl
            target_source = "provided"
        elif self._valid_pnl(self._pnl_cache.get(alpha_id)):
            target = self._pnl_cache[alpha_id]
            target_source = "memory"
        else:
            target = pnls.get(alpha_id)
            if target is not None:
                target_source = "local"

        fetch_ms = 0.0
        if target is None or len(_series(target)) < 2:
            self._check_circuit(alpha_id)
            target_source = "upstream"
            fetch_start = time.perf_counter()
            try:
                with self._source_semaphore:
                    # 排队期间可能已被其他线程回填内存缓存，拿到闸门后先复用。
                    cached = self._pnl_cache.get(alpha_id)
                    if self._valid_pnl(cached):
                        target = cached
                        target_source = "memory"
                    else:
                        target = auth.fetch_pnl(
                            self._get_session(), alpha_id, log=self._log, refresh_session=self._refresh
                        )
                        self._pnl_cache[alpha_id] = target
            except auth.UpstreamRateLimited as exc:
                self._circuit[alpha_id] = time.monotonic() + _CIRCUIT_TTL_SECONDS
                self._log(f"[corr] alpha={alpha_id} 回源被限流，进入 {_CIRCUIT_TTL_SECONDS:.0f}s 熔断：{exc}")
                raise
            fetch_ms = (time.perf_counter() - fetch_start) * 1000

        with self._lock:
            self._last_target = target

        calc_start = time.perf_counter()
        result = calculate(target, alpha_id, region_norm, alphas, pnls, references)
        calc_ms = (time.perf_counter() - calc_start) * 1000
        total_ms = (time.perf_counter() - started) * 1000

        self._log(
            f"[corr] alpha={alpha_id} region={region_norm} "
            f"peers={len(alphas)} refs={len(references)} "
            f"pool={'hit' if pool_cached else 'load'} "
            f"pool_load={pool_load_ms:.1f}ms target={target_source} "
            f"fetch={fetch_ms:.1f}ms calc={calc_ms:.1f}ms total={total_ms:.1f}ms"
        )
        return result

    def status(self) -> dict:
        with self._lock:
            pools = {
                region: {"alpha_count": len(alphas), "reference_count": len(references), "source": source}
                for region, (alphas, _pnls, references, source) in self._pools.items()
            }
            account = self._account
        return {"account": account, "pools": pools}

    # ---- 写：回写已知平台 PC ----

    def save_pc(self, alpha_id: str, region: str, value: float) -> None:
        with self._lock:
            target = self._last_target
            if target is None:
                raise ValueError("尚无目标 Alpha 的 PnL，无法回写 PC")
            account = self.account()
            alpha = {"id": alpha_id, "settings": {"region": region}}
            # 追加到内存参考池必须在锁内；写库用锁内取到的 target 快照，避免串到其他目标。
            for _alphas, _pnls, references, _source in list(self._pools.values()):
                references.append((alpha, target, value))
        self._repo.ensure_schema()
        self._repo.upsert_pc(account, alpha_id, alpha, target, value)

    # ---- 写：提交成功后入缓存 ----

    def cache_submitted(self, alpha_id: str, prod_corr: float | None = None) -> dict:
        account = self.account()
        session = self._get_session()
        alpha = auth.get_json(
            session,
            f"{API}{ALPHA_DETAIL_PATH.format(alpha_id=alpha_id)}",
            log=self._log,
            refresh_session=self._refresh,
        )
        if not isinstance(alpha, dict) or str(alpha.get("id") or "") != str(alpha_id):
            raise ValueError(f"无法读取已提交 Alpha {alpha_id} 的有效详情")
        pnl = auth.fetch_pnl(session, alpha_id, log=self._log, refresh_session=self._refresh)
        self._repo.ensure_schema()

        region = str((alpha.get("settings") or {}).get("region") or alpha.get("region") or "").strip().upper()
        alpha_for_prodmemo = dict(alpha)
        alpha_for_prodmemo["accountWqId"] = account
        alpha_for_prodmemo["submitted"] = bool(
            alpha.get("dateSubmitted") and alpha.get("status") != "UNSUBMITTED"
        )
        pnl_for_prodmemo = dict(pnl)
        pnl_for_prodmemo["accountWqId"] = account

        try:
            platform_pc = float(prod_corr) if prod_corr is not None else None
        except (TypeError, ValueError):
            platform_pc = None
        if platform_pc is None:
            metrics = alpha.get("metrics") if isinstance(alpha.get("metrics"), dict) else {}
            try:
                platform_pc = float(metrics.get("prodCorrelation"))
            except (TypeError, ValueError):
                platform_pc = None
        if platform_pc is not None and not math.isfinite(platform_pc):
            platform_pc = None
        if platform_pc is not None:
            platform_pc = max(-1.0, min(1.0, platform_pc))

        ids = self._repo.read_snapshot_ids(account)
        if alpha_id not in ids:
            ids.append(alpha_id)
        self._repo.upsert_cached_alpha(account, alpha_id, alpha, pnl)
        self._repo.replace_snapshot(account, ids)

        mirror_warning = None
        if region:
            try:
                self._repo.upsert_prodmemo_personal(
                    account, region, alpha_id, alpha_for_prodmemo, pnl_for_prodmemo, platform_pc
                )
            except Exception as exc:  # 本地缓存仍是本写路径的权威，镜像失败仅记录
                mirror_warning = f"ProdMemo MySQL 个人镜像写入失败: {exc}"
                self._log(f"[{alpha_id}] {mirror_warning}")

        self._log(f"[{alpha_id}] 已将提交成功的 Alpha 和 PnL 加入本地相关性缓存")
        return {"ok": True, "alpha_id": alpha_id, "region": region, "cached": True, "mirror_warning": mirror_warning}

    # ---- 写：全量/增量同步 ----

    def sync(self, refresh: bool = False, cancel_event=None) -> dict:
        account = self.account()
        session = self._get_session()
        self._repo.ensure_schema()
        self._log("分页读取已提交 Alpha")
        alphas = auth.submitted_alphas(session, cancel_event, log=self._log, refresh_session=self._refresh)
        existing = self._repo.existing_pnl_ids(account)
        self._log(
            f"已提交 Alpha {len(alphas)} 条，需要获取 PnL "
            f"{len(alphas) if refresh else len(set(alphas) - existing)} 条"
        )
        failed: list[str] = []
        for index, (alpha_id, alpha) in enumerate(alphas.items(), 1):
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("已取消")
            pnl = None
            if refresh or alpha_id not in existing:
                self._log(f"[{index}/{len(alphas)}] [{alpha_id}] 获取 PnL")
                try:
                    pnl = auth.fetch_pnl(session, alpha_id, log=self._log, refresh_session=self._refresh)
                except (RuntimeError, ValueError, requests.HTTPError) as exc:
                    if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (401, 403):
                        raise
                    self._log(f"[{alpha_id}] PnL 同步失败，继续处理后续 Alpha：{exc}")
                    failed.append(alpha_id)
                    continue
            self._repo.upsert_sync_alpha(account, alpha_id, alpha, pnl)
            if index % 100 == 0 or index == len(alphas):
                self._log(f"本地缓存同步进度: {index}/{len(alphas)}")

        # 仅在完整同步后发布清单，失败时保留原清单和已落库的数据供下次复用。
        if failed:
            raise RuntimeError(f"{len(failed)} 条 PnL 同步失败，未发布新清单：{', '.join(failed)}")
        self._repo.replace_snapshot(account, list(alphas))
        with self._lock:
            self._pools.clear()
        self._log(f"本地缓存同步完成，共 {len(alphas)} 条")
        return {"ok": True, "synced": len(alphas), "refresh": refresh}
