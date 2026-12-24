"""内核服务：池缓存、相关性计算与三个写入口。

不绑定 HTTP，出入参只用普通数据结构，可供其他 Python 项目直接 import，
也由 HTTP 层包装。数据源只有 MySQL，不读取任何业务结果表。
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, TypeGuard

import requests

from . import auth
from .algorithm import calculate, _series
from .config import AppConfig
from .constants import ALPHA_DETAIL_PATH, API
from .repository import Repository

_logger = logging.getLogger(__name__)

# JSON 反序列化后的 PnL / Alpha 详情结构，键固定为字符串，值随平台返回而定。
_Pnl = dict[str, Any]
_Alpha = dict[str, Any]
_Revision = tuple[Any, ...]
_Pool = tuple[dict[str, _Alpha], dict[str, _Pnl], list[Any], str]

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
        log: Callable[..., object] | None = None,
    ):
        self._config = config
        self._repo = Repository(config.db)
        self._external_session = session
        self._refresh_session = refresh_session
        self._log: Callable[..., object] = log or _logger.info
        self._session: requests.Session | None = None
        # 自建会话的创建时刻（monotonic）；用于到期前主动重建，注入的外部会话不管生命周期。
        self._session_created_at: float | None = None
        self._account: str | None = None
        # region -> (alphas, pnls, references, source)
        self._pools: dict[str, _Pool] = {}
        # 按加载前的数据库版本标记池，只有依赖本地兜底数据的池才记录本地版本。
        self._pool_revisions: dict[str, _Revision] = {}
        # 个人 PC 的变化只刷新补充曲线，不重新加载数万条共享参考。
        self._pc_lock = threading.Lock()
        self._pc_revision: _Revision | None = None
        self._pc_by_region: dict[str, dict[str, Any]] = {}
        # 仅保存成功计算过的目标供回写。限制引用数，避免长期保留调用方传入的大曲线。
        self._targets: OrderedDict[tuple[str, str], _Pnl] = OrderedDict()
        # 保护上面几份共享可变状态；临界区只做内存读写，池加载/计算/IO 在锁外。
        self._lock = threading.RLock()
        # 同一地区只允许一个线程加载，避免大查询占满连接池。
        self._pool_locks: dict[str, threading.Lock] = {}
        # 回源并发闸门：同一时刻只允许一个上游 PnL 请求在途。
        self._source_semaphore = threading.Semaphore(_SOURCE_MAX_CONCURRENT)
        # 进程内短期缓存本次已取到的 PnL（不落库），一批内重复预检直接命中。
        self._pnl_cache: dict[tuple[str, str], _Pnl] = {}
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

    def _local_pc(self, region: str) -> dict[str, Any]:
        account = self.account()
        with self._pc_lock:
            revision = self._repo.local_cache_revision(account)
            if revision is None:
                return {}
            if revision != self._pc_revision:
                self._pc_by_region = self._repo.load_local_pc_references(account)
                self._pc_revision = revision
            return self._pc_by_region.get(region, {})

    def _ensure_pool(self, region: str) -> tuple[dict[str, _Alpha], dict[str, _Pnl], list[Any]]:
        region = region.upper()
        account = self.account()
        with self._lock:
            region_lock = self._pool_locks.setdefault(region, threading.Lock())

        # 同地区串行检查和加载，不在全局锁内执行数据库查询。
        with region_lock:
            with self._lock:
                cached = self._pools.get(region)
                previous = self._pool_revisions.get(region)
            revision = (self._repo.prodmemo_cache_revision(account, region),)
            if cached and previous and previous[:1] == revision:
                if len(previous) == 1 or previous[1] == self._repo.local_cache_revision(account):
                    return cached[:3]

            alphas, pnls, references, personal_count, shared_count = self._repo.load_prodmemo_mysql(account, region)
            if not alphas:
                revision += (self._repo.local_cache_revision(account),)

            if pnls or references:
                # 插件按每种指标的候选日期并集前向填充。混入额外曲线即使没有
                # 成为最大值，也可能改变所有相关性。个人镜像缺失时才使用本地补充。
                mirrored = len(alphas)
                if not mirrored:
                    local_alphas, local_pnls, _ = self._repo.load_local_personal(account, region)
                    alphas.update(local_alphas)
                    for key in local_alphas:
                        pnls.setdefault(key, local_pnls[key])
                pool = (alphas, pnls, references, "prodmemo_mysql")
                self._log(
                    f"本地相关性使用 MySQL ProdMemo {region} 缓存: "
                    f"已提交 Alpha {len(alphas)} 条（镜像 {mirrored}，本地补充 {len(alphas) - mirrored}），"
                    f"PC 参考（共享 {shared_count}，个人镜像 {personal_count}）"
                )
            else:
                self._repo.ensure_schema()
                alphas, pnls, references = self._repo.load_local_cache(account)
                pool = (alphas, pnls, references, "local_correlation_cache")
                self._log(f"本地相关性缓存: 已提交 Alpha {len(alphas)} 条，PC参考 {len(references)} 条")

            # 加载期间若桥接又提交了一批数据，下次检查会发现差异，不能给旧池
            # 贴上查询结束后的新版本号。
            with self._lock:
                self._pools[region] = pool
                self._pool_revisions[region] = revision
            return alphas, pnls, references

    # ---- 读：计算 ----

    @staticmethod
    def _valid_pnl(data: object) -> TypeGuard[_Pnl]:
        if not isinstance(data, dict) or data.get("downsampled") is True:
            # 平台 MCP 的展示用抽样曲线缺少大多数交易日，不能当作完整日频曲线。
            return False
        return len(_series(data)) >= 2

    def _check_circuit(self, alpha_id: str) -> None:
        until = self._circuit.get(alpha_id)
        if until is None:
            return
        if time.monotonic() < until:
            raise auth.UpstreamRateLimited(f"{alpha_id} 处于限流冷却期，稍后重试")
        self._circuit.pop(alpha_id, None)

    def calculate(
        self, alpha_id: str, region: str, pnl: _Pnl | None = None, *, include_local_pc: bool = True
    ) -> dict[str, Any]:
        region_norm = region.strip().upper()
        key = (region_norm, alpha_id)
        started = time.perf_counter()

        with self._lock:
            previous_pool = self._pools.get(region_norm)
        pool_start = time.perf_counter()
        alphas, pnls, references = self._ensure_pool(region_norm)
        local_pc = self._local_pc(region_norm) if include_local_pc else {}
        pool_load_ms = (time.perf_counter() - pool_start) * 1000
        pool_action = "load" if previous_pool is None else "hit" if previous_pool[0] is alphas else "reload"
        del previous_pool

        # 调用方显式传入优先。桥接同步的新 PnL 优先于此前回源的进程缓存。
        target: _Pnl | None = None
        target_source = "upstream"
        for source, candidate in (
            ("provided", pnl), ("local", pnls.get(alpha_id)), ("memory", self._pnl_cache.get(key))
        ):
            if self._valid_pnl(candidate):
                target, target_source = candidate, source
                break

        fetch_ms = 0.0
        if target is None:
            self._check_circuit(alpha_id)
            target_source = "upstream"
            fetch_start = time.perf_counter()
            try:
                with self._source_semaphore:
                    # 排队期间可能已被其他线程回填内存缓存，拿到闸门后先复用。
                    cached = self._pnl_cache.get(key)
                    if self._valid_pnl(cached):
                        target = cached
                        target_source = "memory"
                    else:
                        target = auth.fetch_pnl(
                            self._get_session(), alpha_id, log=self._log, refresh_session=self._refresh
                        )
                        self._pnl_cache[key] = target
            except auth.UpstreamRateLimited as exc:
                self._circuit[alpha_id] = time.monotonic() + _CIRCUIT_TTL_SECONDS
                self._log(f"[corr] alpha={alpha_id} 回源被限流，进入 {_CIRCUIT_TTL_SECONDS:.0f}s 熔断：{exc}")
                raise
            fetch_ms = (time.perf_counter() - fetch_start) * 1000

        # 上游回源可能返回非法结构；显式断言既保证后续写入的类型，也避免脏数据进入缓存。
        if not isinstance(target, dict):
            raise ValueError(f"{alpha_id} 未获得有效 PnL 数据")

        calc_start = time.perf_counter()
        result = calculate(target, alpha_id, region_norm, alphas, pnls, references, local_pc=local_pc)
        with self._lock:
            self._targets[key] = target
            self._targets.move_to_end(key)
            if len(self._targets) > 256:
                self._targets.popitem(last=False)
        calc_ms = (time.perf_counter() - calc_start) * 1000
        total_ms = (time.perf_counter() - started) * 1000

        self._log(
            f"[corr] alpha={alpha_id} region={region_norm} "
            f"peers={len(alphas)} refs={len(references)} local_pc_candidates={len(local_pc)} "
            f"pool={pool_action} "
            f"pool_load={pool_load_ms:.1f}ms target={target_source} "
            f"fetch={fetch_ms:.1f}ms calc={calc_ms:.1f}ms total={total_ms:.1f}ms"
        )
        return result

    def status(self) -> dict[str, Any]:
        with self._lock:
            pools = {
                region: {"alpha_count": len(alphas), "reference_count": len(references), "source": source}
                for region, (alphas, _pnls, references, source) in self._pools.items()
            }
            account = self._account
        return {"account": account, "pools": pools}

    # ---- 写：回写已知平台 PC ----

    def save_pc(self, alpha_id: str, region: str, value: float) -> None:
        region = region.strip().upper()
        if not math.isfinite(value) or not -1 <= value <= 1:
            raise ValueError("PC 必须是 [-1, 1] 内的有限数值")
        with self._lock:
            target = self._targets.get((region, alpha_id))
        if target is None:
            raise ValueError(f"尚无目标 Alpha 的 PnL，无法回写 PC，请先计算 {region}/{alpha_id}")
        account = self.account()
        alpha = {"id": alpha_id, "settings": {"region": region}}
        self._repo.ensure_schema()
        self._repo.upsert_pc(account, alpha_id, alpha, target, value)
        # 同秒同值纠正 PnL 也必须重读。补充曲线和镜像参考分别缓存。
        with self._pc_lock:
            self._pc_revision = None
        with self._lock:
            if len(self._pool_revisions.get(region, ())) == 2:
                self._pool_revisions.pop(region, None)

    # ---- 写：提交成功后入缓存 ----

    def cache_submitted(self, alpha_id: str, prod_corr: float | None = None) -> dict[str, Any]:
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
            metrics = alpha.get("metrics")
            if not isinstance(metrics, dict):
                metrics = {}
            try:
                raw_pc = metrics.get("prodCorrelation")
                platform_pc = float(raw_pc) if raw_pc is not None else None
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

        with self._lock:
            self._pool_revisions.pop(region, None)
        self._log(f"[{alpha_id}] 已将提交成功的 Alpha 和 PnL 加入本地相关性缓存")
        return {"ok": True, "alpha_id": alpha_id, "region": region, "cached": True, "mirror_warning": mirror_warning}

    # ---- 写：全量/增量同步 ----

    def sync(self, refresh: bool = False, cancel_event=None) -> dict[str, Any]:
        account = self.account()
        session = self._get_session()
        self._repo.ensure_schema()
        self._log("分页读取已提交 Alpha")
        alphas = auth.submitted_alphas(session, cancel_event, log=self._log, refresh_session=self._refresh)

        # 只读一次现有缓存状态：既用于判断哪些 PnL 缺失，也用于判断详情是否变化，
        # 避免无变化时仍对全部 Alpha 逐条重写（634 行写放大）。
        state = self._repo.existing_cache_state(account)
        need_fetch = [
            alpha_id
            for alpha_id in alphas
            if refresh or alpha_id not in state or not state[alpha_id][1]
        ]
        self._log(f"已提交 Alpha {len(alphas)} 条，需要获取 PnL {len(need_fetch)} 条")

        failed: list[str] = []
        changed = 0
        for index, (alpha_id, alpha) in enumerate(alphas.items(), 1):
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("已取消")
            pnl = None
            if alpha_id in need_fetch:
                self._log(f"[{index}/{len(alphas)}] [{alpha_id}] 获取 PnL")
                try:
                    pnl = auth.fetch_pnl(session, alpha_id, log=self._log, refresh_session=self._refresh)
                except (RuntimeError, ValueError, requests.HTTPError) as exc:
                    if isinstance(exc, requests.HTTPError) and exc.response is not None and exc.response.status_code in (401, 403):
                        raise
                    self._log(f"[{alpha_id}] PnL 同步失败，继续处理后续 Alpha：{exc}")
                    failed.append(alpha_id)
                    continue
            # 详情未变且无需补 PnL 时跳过写库：这是空跑同步的主要开销来源。
            previous = state.get(alpha_id)
            if pnl is None and previous is not None and previous[0] == json.dumps(alpha):
                if index % 100 == 0 or index == len(alphas):
                    self._log(f"本地缓存同步进度: {index}/{len(alphas)}")
                continue
            self._repo.upsert_sync_alpha(account, alpha_id, alpha, pnl)
            changed += 1
            if index % 100 == 0 or index == len(alphas):
                self._log(f"本地缓存同步进度: {index}/{len(alphas)}")

        # 仅在完整同步后发布清单，失败时保留原清单和已落库的数据供下次复用。
        if failed:
            raise RuntimeError(f"{len(failed)} 条 PnL 同步失败，未发布新清单：{', '.join(failed)}")

        snapshot_ids = list(alphas)
        snapshot_changed = set(self._repo.read_snapshot_ids(account)) != set(snapshot_ids)
        if not changed and not snapshot_changed:
            # 无任何变化：不重写清单、不清池，下一次计算继续命中内存池。
            self._log(f"本地缓存已是最新，共 {len(alphas)} 条，跳过本次同步")
            return {"ok": True, "synced": len(alphas), "refresh": refresh, "skipped": True}

        self._repo.replace_snapshot(account, snapshot_ids)
        with self._lock:
            self._pools.clear()
            self._pool_revisions.clear()
        self._log(f"本地缓存同步完成，共 {len(alphas)} 条，更新 {changed} 条")
        return {"ok": True, "synced": len(alphas), "refresh": refresh, "skipped": False}
