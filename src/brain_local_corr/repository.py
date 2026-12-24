"""MySQL 仓储层。

只读写本能力依赖的两张缓存表：`local_correlation_cache` 与
`prodmemo_mysql_cache`；不读取、不关联任何业务结果表。
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.engine import Engine

from .algorithm import _compact_series, _json_value
from .config import DatabaseConfig
from .constants import SNAPSHOT_MARKER

# 表名只允许字母/数字/下划线，避免拼接 DDL/DML 时被注入。
_SAFE_TABLE_NAME = re.compile(r"^[A-Za-z0-9_]+$")

_LOCAL_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS local_correlation_cache (
    id BIGINT NOT NULL AUTO_INCREMENT,
    account_id VARCHAR(128) NOT NULL,
    alpha_id VARCHAR(128) NOT NULL,
    alpha_json LONGTEXT NULL,
    pnl_json LONGTEXT NULL,
    prod_corr DOUBLE NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY uq_local_correlation_account_alpha (account_id, alpha_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

_PRODMEMO_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS prodmemo_mysql_cache (
    id BIGINT NOT NULL AUTO_INCREMENT,
    account_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
    region VARCHAR(16) COLLATE utf8mb4_bin NOT NULL,
    alpha_id VARCHAR(128) COLLATE utf8mb4_bin NOT NULL,
    alpha_json JSON NULL,
    pnl_json JSON NOT NULL,
    prod_corr DOUBLE NULL,
    source_hash CHAR(64) NULL,
    PRIMARY KEY (id, account_id, region, alpha_id),
    UNIQUE KEY uniq_one (account_id, region, alpha_id),
    KEY idx_account_id (account_id),
    KEY idx_region (region),
    KEY idx_alpha_id (alpha_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci
"""


def _table_missing(exc: Exception) -> bool:
    return isinstance(exc, ProgrammingError) and getattr(exc.orig, "args", ())[:1] == (1146,)


class Repository:
    def __init__(self, db_config: DatabaseConfig):
        self.engine: Engine = create_engine(
            db_config.sqlalchemy_url(),
            pool_pre_ping=True,
            pool_recycle=3600,
            pool_size=db_config.pool_size,
            max_overflow=db_config.max_overflow,
            pool_timeout=db_config.pool_timeout,
        )

    def close(self) -> None:
        self.engine.dispose()

    # ---- 建表 ----

    def ensure_schema(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(text(_LOCAL_CACHE_DDL))
            conn.execute(text(_PRODMEMO_CACHE_DDL))
            self._ensure_local_unique_key(conn)

    @staticmethod
    def _ensure_local_unique_key(conn, table: str = "local_correlation_cache") -> None:
        """确保 local_correlation_cache 具备 (account_id, alpha_id) 唯一键。

        历史库可能由旧版本/手工建表产生：主键为 (id, account_id, alpha_id)、
        缺少唯一键。此时 ``INSERT ... ON DUPLICATE KEY UPDATE`` 永不命中，
        每次写入都会插入新行，导致同一 Alpha 出现十几份、快照行重复堆积。

        去重不能简单"保留 max(id)"：旧链路对已存在的 Alpha 会插入一行
        ``pnl_json=NULL`` 的占位（因 ON DUPLICATE 未命中），最新行往往没有 PnL，
        而 PnL 只存在于较早的行。故按 (account_id, alpha_id) 归并：
        保留 max(id) 为主行，并用组内各列"最新非空值"回填 PnL、prod_corr、
        alpha_json，再删除其余行，最后补建唯一键。

        Args:
            conn: 处于事务中的连接。
            table: 目标表名，仅允许字母/数字/下划线（测试可指向临时表）。
        """
        if not _SAFE_TABLE_NAME.match(table):
            raise ValueError(f"非法表名：{table}")

        rows = conn.execute(text(f"SHOW INDEX FROM `{table}`")).fetchall()
        has_unique = any(row.Key_name != "PRIMARY" and row.Non_unique == 0 for row in rows)
        if has_unique:
            return

        # 1) 归并：把组内各列最新的非空值回填到 max(id) 主行，避免去重丢 PnL。
        conn.execute(
            text(
                f"""
                UPDATE `{table}` t
                JOIN (
                    SELECT account_id, alpha_id,
                           MAX(id) AS max_id,
                           MAX(CASE WHEN pnl_json IS NOT NULL THEN id END) AS pnl_id,
                           MAX(CASE WHEN prod_corr IS NOT NULL THEN id END) AS pc_id,
                           MAX(CASE WHEN alpha_json IS NOT NULL THEN id END) AS alpha_id_row
                    FROM `{table}`
                    GROUP BY account_id, alpha_id
                ) g ON t.account_id = g.account_id AND t.alpha_id = g.alpha_id
                     AND t.id = g.max_id
                LEFT JOIN `{table}` p ON p.id = g.pnl_id
                LEFT JOIN `{table}` a ON a.id = g.alpha_id_row
                LEFT JOIN `{table}` pc ON pc.id = g.pc_id
                SET t.pnl_json = COALESCE(t.pnl_json, p.pnl_json),
                    t.alpha_json = COALESCE(t.alpha_json, a.alpha_json),
                    t.prod_corr = COALESCE(t.prod_corr, pc.prod_corr)
                """
            )
        )
        # 2) 删除组内非主行（每个 (account_id, alpha_id) 仅保留 max(id) 一行）。
        conn.execute(
            text(
                f"""
                DELETE t FROM `{table}` t
                JOIN (
                    SELECT account_id, alpha_id, MAX(id) AS keep_id
                    FROM `{table}`
                    GROUP BY account_id, alpha_id
                ) k ON t.account_id = k.account_id AND t.alpha_id = k.alpha_id
                WHERE t.id < k.keep_id
                """
            )
        )
        # 3) 补建唯一键，恢复 upsert 与「快照单行」语义。
        conn.execute(
            text(
                f"ALTER TABLE `{table}` "
                "ADD UNIQUE KEY uq_local_correlation_account_alpha (account_id, alpha_id)"
            )
        )

    # ---- ProdMemo 镜像读取（个人行 + 全局共享参考）----

    def load_prodmemo_mysql(self, account: str, region: str):
        alphas: dict[str, dict[str, Any]] = {}
        pnls: dict[str, dict[str, Any]] = {}
        references: list[Any] = []
        shared_count = 0
        personal_count = 0
        try:
            with self.engine.connect() as conn:
                rows = conn.execution_options(yield_per=64).execute(
                    text(
                        """
                        SELECT account_id, alpha_id, alpha_json, pnl_json, prod_corr
                        FROM prodmemo_mysql_cache
                        WHERE account_id IN ('', :account) AND region = :region
                        """
                    ),
                    {"account": account, "region": region.upper()},
                )
                for row in rows:
                    pnl = _json_value(row.pnl_json)
                    if not isinstance(pnl, dict) or not isinstance(pnl.get("records"), list):
                        continue
                    pc = row.prod_corr
                    if row.account_id:
                        alpha = _json_value(row.alpha_json) if row.alpha_json else None
                        if not isinstance(alpha, dict):
                            continue
                        pnls[row.alpha_id] = pnl
                        if alpha.get("submitted"):
                            alphas[row.alpha_id] = alpha
                        if pc is not None and -1 <= pc <= 1:
                            references.append((alpha, pnl, pc))
                            personal_count += 1
                    elif pc is not None and -1 <= pc <= 1:
                        curve = _compact_series(pnl)
                        if len(curve[0]) >= 2:
                            references.append(({"settings": {"region": region}}, curve, pc))
                            shared_count += 1
        except ProgrammingError as exc:
            if not _table_missing(exc):
                raise
        return alphas, pnls, references, personal_count, shared_count

    @staticmethod
    def _has_source_hash(conn) -> bool:
        # 老版本服务创建的表缺少此列，插件桥接首次同步时会补列。
        return conn.execute(text("SHOW COLUMNS FROM prodmemo_mysql_cache WHERE Field='source_hash'")).first() is not None

    def prodmemo_cache_revision(self, account: str, region: str):
        """按镜像的相同范围检查新增、删除及原地更新，不把曲线传回进程。"""
        try:
            with self.engine.connect() as conn:
                params = {"account": account, "region": region.upper()}
                scope = "account_id IN ('', :account) AND region = :region"
                # 不在主查询中引用 JSON 列，避免 MySQL 为数万条共享曲线读取大字段。
                # 只有旧表或服务自写的无哈希记录需要另查内容。
                revision = ()
                if self._has_source_hash(conn):
                    row = conn.execute(
                        text(f"""
                            SELECT COUNT(*), COALESCE(MAX(id), 0),
                                   COALESCE(SUM(CRC32(CONCAT_WS('|', account_id, alpha_id,
                                       source_hash, prod_corr))), 0),
                                   COUNT(*) - COUNT(source_hash)
                            FROM prodmemo_mysql_cache WHERE {scope}
                        """), params,
                    ).one()
                    revision = tuple(row)
                    if not row[-1]:
                        return revision
                    scope += " AND source_hash IS NULL"
                digest = conn.execute(
                    text(f"""
                        SELECT COUNT(*), COALESCE(MAX(id), 0),
                               COALESCE(SUM(CRC32(CONCAT_WS('|', account_id, alpha_id,
                                   alpha_json, pnl_json, prod_corr))), 0)
                        FROM prodmemo_mysql_cache WHERE {scope}
                    """), params,
                ).one()
                return revision + tuple(digest)
        except ProgrammingError as exc:
            if not _table_missing(exc):
                raise
            return None

    def local_cache_revision(self, account: str):
        """检测本地清单和个人 PC 的新增、删除及同秒内的数值变化。"""
        try:
            with self.engine.connect() as conn:
                row = conn.execute(
                    text("""
                        SELECT COUNT(*), COALESCE(MAX(id), 0),
                               COALESCE(SUM(CRC32(CONCAT_WS('|', alpha_id, updated_at, prod_corr,
                                   IF(alpha_id = :marker, alpha_json, '')))), 0)
                        FROM local_correlation_cache
                        WHERE account_id = :account
                    """),
                    {"account": account, "marker": SNAPSHOT_MARKER},
                ).one()
                return tuple(row)
        except ProgrammingError as exc:
            if not _table_missing(exc):
                raise
            return None

    def load_local_pc_references(self, account: str) -> dict[str, dict[str, Any]]:
        """只读取当前账号带实测 PC 的行，按地区缓存紧凑曲线，跨地区检查历史串写。"""
        curves = {}
        owners = {}
        try:
            with self.engine.connect() as conn:
                rows = conn.execution_options(yield_per=64).execute(
                    text("""
                        SELECT alpha_id, alpha_json, pnl_json, prod_corr
                        FROM local_correlation_cache
                        WHERE account_id=:account AND alpha_id<>:marker
                          AND prod_corr BETWEEN -1 AND 1 AND pnl_json IS NOT NULL
                        ORDER BY id
                    """),
                    {"account": account, "marker": SNAPSHOT_MARKER},
                )
                for row in rows:
                    try:
                        alpha = _json_value(row.alpha_json)
                        pnl = _json_value(row.pnl_json)
                    except (ValueError, TypeError):
                        continue
                    key = row.alpha_id
                    if not key or not isinstance(alpha, dict) or alpha.get("id") != key:
                        continue
                    settings = alpha.get("settings")
                    if not isinstance(settings, dict) or not isinstance(pnl, dict):
                        continue
                    region = str(settings.get("region") or "").strip().upper()
                    if not region or pnl.get("alphaId") not in (None, "", key):
                        continue
                    if any(item.get("accountWqId") not in (None, "", account) for item in (alpha, pnl)):
                        continue
                    if pnl.get("downsampled") or not isinstance(pnl.get("records"), list):
                        continue
                    days, values = _compact_series(pnl)
                    if len(days) < 3:
                        continue
                    # 旧服务可能把同一条曲线写到多个 ID。无法断定谁正确时全部跳过。
                    fingerprint = hashlib.sha256(days.tobytes() + values.tobytes()).digest()
                    owners.setdefault(fingerprint, set()).add(key)
                    curves[key] = (region, (days, values), row.prod_corr, fingerprint)
        except ProgrammingError as exc:
            if not _table_missing(exc):
                raise
            return {}
        by_region = {}
        for key, (region, curve, pc, fingerprint) in curves.items():
            if len(owners[fingerprint]) == 1:
                by_region.setdefault(region, {})[key] = (curve, pc)
        return by_region

    # ---- 本地缓存读取（sync 完成后的清单池）----

    def load_local_personal(self, account: str, region: str):
        """一次读取本地缓存的「个人」数据，返回 ``(alphas, pnls, references)``。

        背景：``sync`` 只写 ``local_correlation_cache``，不写 ProdMemo 个人镜像；
        而参考池优先走 ProdMemo 分支，若只依赖 ProdMemo 会得到 ``个人 Alpha 0``，
        导致 pool/self 相关性恒为 null。这里把本地已提交 Alpha 补成 peer，
        同时把带平台实测 PC 的行作为下界参考。三者共用一次查询/解析，避免
        重复读取 LONGTEXT 造成冷加载翻倍。

        - ``alphas`` / ``pnls``：仅取快照清单内的已提交 Alpha，供 peer 池使用；
        - ``references``：带 ``prod_corr`` 的行，供 ``prod_lower_bound`` 计算。
        """
        alphas: dict[str, dict[str, Any]] = {}
        pnls: dict[str, dict[str, Any]] = {}
        references: list[Any] = []
        try:
            with self.engine.connect() as conn:
                rows = conn.execute(
                    text(
                        "SELECT alpha_id, alpha_json, pnl_json, prod_corr "
                        "FROM local_correlation_cache WHERE account_id=:account ORDER BY id"
                    ),
                    {"account": account},
                ).fetchall()
        except ProgrammingError as exc:
            if not _table_missing(exc):
                raise
            return alphas, pnls, references

        # 若存在快照清单，则以清单为界，避免把已下线/历史记录混进 peer 池。
        snapshot_row = next((row for row in rows if row.alpha_id == SNAPSHOT_MARKER), None)
        snapshot_ids = None
        if snapshot_row is not None and snapshot_row.alpha_json:
            try:
                snapshot_ids = set(json.loads(snapshot_row.alpha_json))
            except (ValueError, TypeError):
                snapshot_ids = None

        for row in rows:
            if row.alpha_id == SNAPSHOT_MARKER:
                continue
            alpha = _json_value(row.alpha_json) if row.alpha_json else None
            if not isinstance(alpha, dict):
                continue
            # 必须带 region 才能按地区过滤；缺失的旧记录直接跳过。
            row_region = str((alpha.get("settings") or {}).get("region") or "").upper()
            if row_region != region.upper():
                continue
            pnl = _json_value(row.pnl_json) if row.pnl_json else None
            if isinstance(pnl, dict) and isinstance(pnl.get("records"), list):
                if snapshot_ids is None or row.alpha_id in snapshot_ids:
                    alphas[row.alpha_id] = alpha
                    pnls[row.alpha_id] = pnl
                if row.prod_corr is not None and -1 <= row.prod_corr <= 1:
                    references.append((alpha, pnl, row.prod_corr))
        return alphas, pnls, references

    def load_local_cache(self, account: str):
        with self.engine.connect() as conn:
            # ORDER BY id 保证「后写入的行覆盖先前的行」，历史重复行下取值确定。
            rows = conn.execute(
                text(
                    "SELECT alpha_id, alpha_json, pnl_json, prod_corr "
                    "FROM local_correlation_cache WHERE account_id=:account ORDER BY id"
                ),
                {"account": account},
            ).fetchall()
        by_id = {row.alpha_id: row for row in rows}
        snapshot = by_id.get(SNAPSHOT_MARKER)
        if snapshot is None:
            raise ValueError("尚未同步本地相关性缓存，请运行同步接口")
        ids = json.loads(snapshot.alpha_json)
        if any(key not in by_id or not by_id[key].pnl_json or not by_id[key].alpha_json for key in ids):
            raise ValueError("本地相关性缓存不完整，请重新同步")
        alphas = {key: json.loads(by_id[key].alpha_json) for key in ids}
        pnls = {key: json.loads(by_id[key].pnl_json) for key in ids}
        references = [
            (json.loads(row.alpha_json), json.loads(row.pnl_json), row.prod_corr)
            for row in rows
            if row.alpha_id != SNAPSHOT_MARKER and row.alpha_json and row.pnl_json and row.prod_corr is not None
        ]
        return alphas, pnls, references

    def existing_cache_state(self, account: str) -> dict[str, tuple[str | None, bool]]:
        """返回 {alpha_id: (alpha_json 原文, 是否已有 PnL)}。

        供 sync 判断「详情是否变化 / PnL 是否缺失」，避免无变化时仍全量重写。
        """
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT alpha_id, alpha_json, pnl_json FROM local_correlation_cache "
                    "WHERE account_id=:account ORDER BY id"
                ),
                {"account": account},
            ).fetchall()
        return {row.alpha_id: (row.alpha_json, bool(row.pnl_json)) for row in rows}

    # ---- 写入：全量同步 ----

    def upsert_sync_alpha(
        self, account: str, alpha_id: str, alpha: dict[str, Any], pnl: dict[str, Any] | None
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO local_correlation_cache
                        (account_id, alpha_id, alpha_json, pnl_json, updated_at)
                    VALUES (:account, :id, :alpha, :pnl, NOW())
                    ON DUPLICATE KEY UPDATE alpha_json=VALUES(alpha_json),
                        prod_corr=IF(VALUES(pnl_json) IS NULL, prod_corr, NULL),
                        pnl_json=COALESCE(VALUES(pnl_json), pnl_json), updated_at=NOW()
                    """
                ),
                {
                    "account": account,
                    "id": alpha_id,
                    "alpha": json.dumps(alpha),
                    "pnl": json.dumps(pnl) if pnl else None,
                },
            )

    def replace_snapshot(self, account: str, ids: list[str]) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO local_correlation_cache
                        (account_id, alpha_id, alpha_json, updated_at)
                    VALUES (:account, :marker, :ids, NOW())
                    ON DUPLICATE KEY UPDATE alpha_json=VALUES(alpha_json), updated_at=NOW()
                    """
                ),
                {"account": account, "marker": SNAPSHOT_MARKER, "ids": json.dumps(ids)},
            )

    # ---- 写入：提交成功后回写缓存 ----

    def read_snapshot_ids(self, account: str) -> list[str]:
        with self.engine.begin() as conn:
            # 必须取最新一行：历史库可能存在多份快照（唯一键缺失期间累积），
            # 无序 fetchone 会拿到最老的那份，导致清单口径与 load_local_cache 不一致。
            snapshot = conn.execute(
                text(
                    "SELECT alpha_json FROM local_correlation_cache "
                    "WHERE account_id=:account AND alpha_id=:marker "
                    "ORDER BY id DESC LIMIT 1 FOR UPDATE"
                ),
                {"account": account, "marker": SNAPSHOT_MARKER},
            ).fetchone()
        if snapshot and snapshot.alpha_json:
            return json.loads(snapshot.alpha_json)
        return []

    def upsert_cached_alpha(
        self, account: str, alpha_id: str, alpha: dict[str, Any], pnl: dict[str, Any]
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO local_correlation_cache
                        (account_id, alpha_id, alpha_json, pnl_json, updated_at)
                    VALUES (:account, :id, :alpha, :pnl, NOW())
                    ON DUPLICATE KEY UPDATE alpha_json=VALUES(alpha_json),
                        pnl_json=VALUES(pnl_json), updated_at=NOW()
                    """
                ),
                {
                    "account": account,
                    "id": alpha_id,
                    "alpha": json.dumps(alpha),
                    "pnl": json.dumps(pnl),
                },
            )

    def upsert_prodmemo_personal(
        self,
        account: str,
        region: str,
        alpha_id: str,
        alpha: dict[str, Any],
        pnl: dict[str, Any],
        pc: float | None,
    ) -> None:
        with self.engine.begin() as conn:
            # 服务覆盖个人镜像后，桥接上次的哈希已失效，下一次同步需要重新比对。
            clear_hash = ", source_hash=NULL" if self._has_source_hash(conn) else ""
            conn.execute(
                text(
                    f"""
                    INSERT INTO prodmemo_mysql_cache
                        (account_id, region, alpha_id, alpha_json, pnl_json, prod_corr)
                    VALUES (:account, :region, :id, :alpha, :pnl, :pc)
                    ON DUPLICATE KEY UPDATE
                        alpha_json=VALUES(alpha_json), pnl_json=VALUES(pnl_json),
                        prod_corr=VALUES(prod_corr){clear_hash}
                    """
                ),
                {
                    "account": account,
                    "region": region,
                    "id": alpha_id,
                    "alpha": json.dumps(alpha),
                    "pnl": json.dumps(pnl),
                    "pc": pc,
                },
            )

    # ---- 写入：手动回写已知 PC ----

    def upsert_pc(
        self, account: str, alpha_id: str, alpha: dict[str, Any], pnl: dict[str, Any], value: float
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO local_correlation_cache
                        (account_id, alpha_id, alpha_json, pnl_json, prod_corr, updated_at)
                    VALUES (:account, :id, :alpha, :pnl, :pc, NOW())
                    ON DUPLICATE KEY UPDATE pnl_json=VALUES(pnl_json),
                        prod_corr=VALUES(prod_corr), updated_at=NOW()
                    """
                ),
                {
                    "account": account,
                    "id": alpha_id,
                    "alpha": json.dumps(alpha),
                    "pnl": json.dumps(pnl),
                    "pc": value,
                },
            )
