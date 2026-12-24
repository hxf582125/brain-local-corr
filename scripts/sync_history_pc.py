"""独立运维脚本：回填本地缓存中历史缺失的 prod_corr。

定位：不在 HTTP 服务 / 内核调用链路上，仅由人工按需运行。
口径：
  1. 先从 `prodmemo_mysql_cache` 镜像按 alpha_id 匹配已有 PC（个人行或全局共享行）；
  2. 镜像未命中的条目，再走平台接口取 `metrics.prodCorrelation`（逐条限流、失败跳过）。

注意：本脚本不读取、不关联 `alpha_results` 业务表。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

# 允许直接 `python scripts/sync_history_pc.py` 运行。
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sqlalchemy import text  # noqa: E402

from brain_local_corr.config import load_config  # noqa: E402
from brain_local_corr.repository import Repository  # noqa: E402


def _missing_pcs(repo: Repository, account: str) -> list[dict[str, Any]]:
    with repo.engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT alpha_id, alpha_json, pnl_json FROM local_correlation_cache "
                "WHERE account_id=:account AND prod_corr IS NULL"
            ),
            {"account": account},
        ).fetchall()
    return [{"alpha_id": row.alpha_id, "alpha_json": row.alpha_json, "pnl_json": row.pnl_json} for row in rows]


def _mirror_pc(repo: Repository, account: str, alpha_id: str) -> float | None:
    with repo.engine.connect() as conn:
        row = conn.execute(
            text(
                "SELECT prod_corr FROM prodmemo_mysql_cache "
                "WHERE alpha_id=:id AND prod_corr IS NOT NULL "
                "AND account_id IN ('', :account) LIMIT 1"
            ),
            {"id": alpha_id, "account": account},
        ).fetchone()
    return row.prod_corr if row else None


def _backfill(repo: Repository, account: str, alpha_id: str, pc: float) -> None:
    with repo.engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE local_correlation_cache SET prod_corr=:pc, updated_at=NOW() "
                "WHERE account_id=:account AND alpha_id=:id"
            ),
            {"account": account, "id": alpha_id, "pc": pc},
        )


def main() -> int:
    config = load_config()
    repo = Repository(config.db)
    try:
        # TODO: 接入已登录会话后，对镜像未命中的条目逐条调用平台详情接口，
        # 读取 metrics.prodCorrelation；做好限流与失败跳过，不中断整批。
        account = _resolve_account(repo)
        missing = _missing_pcs(repo, account)
        print(f"账号 {account}：缺失 PC 条目 {len(missing)} 条")

        filled, pending = 0, 0
        for item in missing:
            alpha_id = item["alpha_id"]
            pc = _mirror_pc(repo, account, alpha_id)
            if pc is not None:
                _backfill(repo, account, alpha_id, pc)
                filled += 1
                print(f"[镜像回填] {alpha_id} -> {pc}")
            else:
                pending += 1
                print(f"[待平台接口] {alpha_id}")
        print(f"完成：镜像回填 {filled} 条，待平台接口 {pending} 条")
        return 0
    finally:
        repo.close()


def _resolve_account(repo: Repository) -> str:
    # 历史回填按当前账号取 local 表归属；此处直接读取该表已有的 account_id。
    with repo.engine.connect() as conn:
        row = conn.execute(text("SELECT DISTINCT account_id FROM local_correlation_cache LIMIT 1")).fetchone()
    if not row:
        raise SystemExit("local_correlation_cache 尚无数据，请先运行同步")
    return row.account_id


if __name__ == "__main__":
    sys.exit(main())
