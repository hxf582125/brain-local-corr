"""MySQL 仓储层。

只读写本能力依赖的两张缓存表：`local_correlation_cache` 与
`prodmemo_mysql_cache`；不读取、不关联任何业务结果表。
"""

from __future__ import annotations

import json

from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.engine import Engine

from .algorithm import _compact_series, _json_value
from .config import DatabaseConfig
from .constants import SNAPSHOT_MARKER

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

    # ---- ProdMemo 镜像读取（个人行 + 全局共享参考）----

    def load_prodmemo_mysql(self, account: str, region: str):
        alphas: dict = {}
        pnls: dict = {}
        references: list = []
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

    # ---- 本地缓存读取（sync 完成后的清单池）----

    def load_personal_pc_references(self, account: str, region: str):
        """读取 local_correlation_cache 中已知的个人平台 PC 参考。

        提交链路把平台实测 PC 回写到这里（不在 ProdMemo 镜像里），
        这些参考同样参与下界计算；漏掉会让参考池变小、下界被系统性低估。
        只取带 region 标注的行，避免把其它地区的历史记录混进来。
        """
        references: list = []
        try:
            with self.engine.connect() as conn:
                rows = conn.execute(
                    text(
                        "SELECT alpha_id, alpha_json, pnl_json, prod_corr "
                        "FROM local_correlation_cache WHERE account_id=:account"
                    ),
                    {"account": account},
                ).fetchall()
        except ProgrammingError as exc:
            if not _table_missing(exc):
                raise
            return references
        for row in rows:
            if row.alpha_id == SNAPSHOT_MARKER or row.prod_corr is None:
                continue
            if not (-1 <= row.prod_corr <= 1):
                continue
            alpha = _json_value(row.alpha_json) if row.alpha_json else None
            if not isinstance(alpha, dict):
                continue
            # 参考必须带 region，否则无法按地区过滤；缺失的旧记录直接跳过。
            row_region = str((alpha.get("settings") or {}).get("region") or "").upper()
            if row_region != region.upper():
                continue
            pnl = _json_value(row.pnl_json) if row.pnl_json else None
            if not isinstance(pnl, dict) or not isinstance(pnl.get("records"), list):
                continue
            references.append((alpha, pnl, row.prod_corr))
        return references

    def load_local_cache(self, account: str):
        with self.engine.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT alpha_id, alpha_json, pnl_json, prod_corr "
                    "FROM local_correlation_cache WHERE account_id=:account"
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

    def existing_pnl_ids(self, account: str) -> set[str]:
        with self.engine.connect() as conn:
            rows = conn.execute(
                text("SELECT alpha_id, pnl_json FROM local_correlation_cache WHERE account_id=:account"),
                {"account": account},
            ).fetchall()
        return {row.alpha_id for row in rows if row.pnl_json}

    # ---- 写入：全量同步 ----

    def upsert_sync_alpha(self, account: str, alpha_id: str, alpha: dict, pnl: dict | None) -> None:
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
            snapshot = conn.execute(
                text(
                    "SELECT alpha_json FROM local_correlation_cache "
                    "WHERE account_id=:account AND alpha_id=:marker FOR UPDATE"
                ),
                {"account": account, "marker": SNAPSHOT_MARKER},
            ).fetchone()
        if snapshot and snapshot.alpha_json:
            return json.loads(snapshot.alpha_json)
        return []

    def upsert_cached_alpha(self, account: str, alpha_id: str, alpha: dict, pnl: dict) -> None:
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
        alpha: dict,
        pnl: dict,
        pc: float | None,
    ) -> None:
        with self.engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO prodmemo_mysql_cache
                        (account_id, region, alpha_id, alpha_json, pnl_json, prod_corr)
                    VALUES (:account, :region, :id, :alpha, :pnl, :pc)
                    ON DUPLICATE KEY UPDATE
                        alpha_json=VALUES(alpha_json), pnl_json=VALUES(pnl_json),
                        prod_corr=VALUES(prod_corr)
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

    def upsert_pc(self, account: str, alpha_id: str, alpha: dict, pnl: dict, value: float) -> None:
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
