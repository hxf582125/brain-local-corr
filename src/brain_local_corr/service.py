"""内核服务：池缓存、相关性计算与三个写入口。

不绑定 HTTP，出入参只用普通数据结构，可供其他 Python 项目直接 import，
也由 HTTP 层包装。数据源只有 MySQL，不读取任何业务结果表。
"""

from __future__ import annotations

import math

import requests

from . import auth
from .algorithm import calculate, _series
from .config import AppConfig
from .constants import ALPHA_DETAIL_PATH, API
from .repository import Repository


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
        self._account: str | None = None
        # region -> (alphas, pnls, references, source)
        self._pools: dict[str, tuple[dict, dict, list, str]] = {}
        self._last_target: dict | None = None

    # ---- 会话与账号 ----

    def _get_session(self) -> requests.Session:
        if self._external_session is not None:
            return self._external_session
        if self._session is None:
            if not self._config.brain.configured:
                raise RuntimeError("未提供 BRAIN 凭据，也未注入已登录会话")
            self._session = auth.create_session(self._config.brain.email, self._config.brain.password)
            if self._session is None:
                raise RuntimeError("BRAIN 登录失败")
        return self._session

    def _refresh(self) -> requests.Session | None:
        if self._refresh_session is not None:
            return self._refresh_session()
        if not self._config.brain.configured:
            return None
        self._session = auth.create_session(self._config.brain.email, self._config.brain.password)
        return self._session

    def account(self) -> str:
        if self._account is None:
            self._account = auth.account_id(self._get_session(), log=self._log)
        return self._account

    def close(self) -> None:
        self._repo.close()

    # ---- 池加载 ----

    def _ensure_pool(self, region: str) -> tuple[dict, dict, list]:
        region = region.upper()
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
            self._pools[region] = (alphas, pnls, references, "prodmemo_mysql")
            self._log(
                f"本地相关性使用 MySQL ProdMemo {region} 缓存: "
                f"个人 Alpha {len(alphas)} 条，个人/共享 PC参考 {personal_count}/{shared_count} 条，"
                f"补充本地缓存个人 PC参考 {len(personal_refs)} 条"
            )
            return alphas, pnls, references

        self._repo.ensure_schema()
        alphas, pnls, references = self._repo.load_local_cache(account)
        self._pools[region] = (alphas, pnls, references, "local_correlation_cache")
        self._log(f"本地相关性缓存: 已提交 Alpha {len(alphas)} 条，PC参考 {len(references)} 条")
        return alphas, pnls, references

    # ---- 读：计算 ----

    def calculate(self, alpha_id: str, region: str) -> dict:
        alphas, pnls, references = self._ensure_pool(region)
        target = pnls.get(alpha_id)
        if target is None or len(_series(target)) < 2:
            target = auth.fetch_pnl(
                self._get_session(), alpha_id, log=self._log, refresh_session=self._refresh
            )
        self._last_target = target
        return calculate(target, alpha_id, region, alphas, pnls, references)

    def status(self) -> dict:
        pools = {
            region: {"alpha_count": len(alphas), "reference_count": len(references), "source": source}
            for region, (alphas, _pnls, references, source) in self._pools.items()
        }
        return {"account": self._account, "pools": pools}

    # ---- 写：回写已知平台 PC ----

    def save_pc(self, alpha_id: str, region: str, value: float) -> None:
        if self._last_target is None:
            raise ValueError("尚无目标 Alpha 的 PnL，无法回写 PC")
        account = self.account()
        alpha = {"id": alpha_id, "settings": {"region": region}}
        # 本批仍可复用已查询的 PC，即使 MySQL 暂不可用。
        for alphas, pnls, references, _source in self._pools.values():
            references.append((alpha, self._last_target, value))
        self._repo.ensure_schema()
        self._repo.upsert_pc(account, alpha_id, alpha, self._last_target, value)

    # ---- 写：提交成功后入缓存 ----

    def cache_submitted(self, alpha_id: str, prod_corr: float | None = None) -> dict:
        account = self.account()
        session = self._get_session()
        alpha = auth.get_json(
            session, f"{API}{ALPHA_DETAIL_PATH.format(alpha_id=alpha_id)}", log=self._log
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
        self._pools.clear()
        self._log(f"本地缓存同步完成，共 {len(alphas)} 条")
        return {"ok": True, "synced": len(alphas), "refresh": refresh}
