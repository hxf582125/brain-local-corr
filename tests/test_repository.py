"""仓储层迁移逻辑测试：唯一键补齐（含去重与 PnL 保留）。

分两层：
- 单元测试（无数据库）：用 mock 连接校验分支判断与 SQL 执行顺序/表名白名单；
- 集成测试（真实 MySQL）：默认跳过，设 ``BRAIN_TEST_MYSQL=1`` 时在临时表上
  构造「最新行无 PnL、旧行有 PnL」等场景，验证去重后 PnL 不丢、唯一键建立。
"""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from brain_local_corr.repository import Repository


def _index_rows(*keys):
    """构造 SHOW INDEX 的返回行；keys 为 (Key_name, Non_unique)。"""
    return [SimpleNamespace(Key_name=name, Non_unique=non_unique) for name, non_unique in keys]


class MigrateUnitTests(unittest.TestCase):
    def test_noop_when_unique_key_already_present(self):
        """已有唯一键时只做一次 SHOW INDEX，不再执行归并/删除/ALTER。"""
        conn = Mock()
        conn.execute.return_value.fetchall.return_value = _index_rows(
            ("PRIMARY", 0), ("uq_local_correlation_account_alpha", 0)
        )

        Repository._ensure_local_unique_key(conn)

        self.assertEqual(conn.execute.call_count, 1)
        self.assertIn("SHOW INDEX", str(conn.execute.call_args.args[0]))

    def test_migrates_in_order_when_unique_key_missing(self):
        """缺唯一键时依次执行 UPDATE(归并) -> DELETE(去重) -> ALTER(补键)。"""
        conn = Mock()
        conn.execute.return_value.fetchall.return_value = _index_rows(("PRIMARY", 0))

        Repository._ensure_local_unique_key(conn)

        self.assertEqual(conn.execute.call_count, 4)
        sqls = [str(call.args[0]) for call in conn.execute.call_args_list]
        self.assertIn("SHOW INDEX", sqls[0])
        self.assertIn("UPDATE", sqls[1])
        self.assertIn("COALESCE", sqls[1])  # 关键：归并用 COALESCE 回填非空值
        self.assertIn("DELETE", sqls[2])
        self.assertIn("ADD UNIQUE KEY", sqls[3])

    def test_custom_table_name_is_quoted(self):
        """表名参数化后应被反引号包裹，保证指向指定表。"""
        conn = Mock()
        conn.execute.return_value.fetchall.return_value = _index_rows(
            ("uq_x", 0)
        )

        Repository._ensure_local_unique_key(conn, table="_scratch_tbl")

        self.assertIn("`_scratch_tbl`", str(conn.execute.call_args.args[0]))

    def test_rejects_unsafe_table_name(self):
        """表名含非法字符时直接拒绝，避免拼接注入。"""
        conn = Mock()
        with self.assertRaises(ValueError):
            Repository._ensure_local_unique_key(conn, table="x; DROP TABLE y")


@unittest.skipUnless(os.getenv("BRAIN_TEST_MYSQL") == "1", "需要真实 MySQL：设 BRAIN_TEST_MYSQL=1")
class MigrateIntegrationTests(unittest.TestCase):
    """在真实 MySQL 的临时表上验证归并去重与 PnL 保留。"""

    SCRATCH = "_llc_mig_scratch"

    @classmethod
    def setUpClass(cls):
        from brain_local_corr.config import load_config

        cls.repo = Repository(load_config().db)
        cls.engine = cls.repo.engine

    @classmethod
    def tearDownClass(cls):
        cls.repo.close()

    def setUp(self):
        with self.engine.begin() as conn:
            conn.execute(
                __import__("sqlalchemy").text(
                    f"""
                    CREATE TABLE IF NOT EXISTS `{self.SCRATCH}` (
                        id BIGINT NOT NULL AUTO_INCREMENT,
                        account_id VARCHAR(128) NOT NULL,
                        alpha_id VARCHAR(128) NOT NULL,
                        alpha_json LONGTEXT NULL,
                        pnl_json LONGTEXT NULL,
                        prod_corr DOUBLE NULL,
                        updated_at DATETIME NOT NULL,
                        PRIMARY KEY (id, account_id, alpha_id)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                    """
                )
            )
            # 复位：移除上次残留的唯一键与数据，回到「缺唯一键」的初始态。
            try:
                conn.execute(
                    __import__("sqlalchemy").text(
                        f"ALTER TABLE `{self.SCRATCH}` DROP INDEX uq_local_correlation_account_alpha"
                    )
                )
            except Exception:  # noqa: BLE001 - 无索引时忽略
                pass
            conn.execute(__import__("sqlalchemy").text(f"DELETE FROM `{self.SCRATCH}`"))

    def _insert(self, account_id, alpha_id, alpha_json, pnl_json, prod_corr):
        from sqlalchemy import text

        with self.engine.begin() as conn:
            conn.execute(
                text(
                    f"INSERT INTO `{self.SCRATCH}` "
                    "(account_id, alpha_id, alpha_json, pnl_json, prod_corr, updated_at) "
                    "VALUES (:acc, :aid, :aj, :pj, :pc, NOW())"
                ),
                {"acc": account_id, "aid": alpha_id, "aj": alpha_json, "pj": pnl_json, "pc": prod_corr},
            )

    def _rows(self, alpha_id):
        from sqlalchemy import text

        with self.engine.connect() as conn:
            return conn.execute(
                text(
                    f"SELECT alpha_json, pnl_json, prod_corr FROM `{self.SCRATCH}` "
                    "WHERE alpha_id=:aid ORDER BY id"
                ),
                {"aid": alpha_id},
            ).fetchall()

    def _has_unique_key(self):
        from sqlalchemy import text

        with self.engine.connect() as conn:
            rows = conn.execute(text(f"SHOW INDEX FROM `{self.SCRATCH}`")).fetchall()
        return any(r.Key_name != "PRIMARY" and r.Non_unique == 0 for r in rows)

    def test_dedupe_keeps_pnl_from_older_row(self):
        """最新行 pnl 为空、旧行有 pnl 时，去重后必须保留 pnl 与最新 prod_corr。"""
        pnl = '{"records": [["2022-01-01", 1]]}'
        # 先插有 pnl 的旧行，再插无 pnl 但带 prod_corr 的新行（模拟旧链路占位）。
        self._insert("acc", "A", '{"id":"A"}', pnl, None)
        self._insert("acc", "A", None, None, 0.7)

        from sqlalchemy import text

        with self.engine.begin() as conn:
            Repository._ensure_local_unique_key(conn, table=self.SCRATCH)

        rows = self._rows("A")
        self.assertEqual(len(rows), 1, "同一 alpha 应仅剩一行")
        self.assertIsNotNone(rows[0].pnl_json, "PnL 必须被回填保留")
        self.assertEqual(rows[0].prod_corr, 0.7)
        self.assertIsNotNone(rows[0].alpha_json, "alpha_json 必须被回填保留")
        self.assertTrue(self._has_unique_key())

    def test_dedupe_backfills_alpha_json(self):
        """最新行 alpha_json 为空时，应从旧行回填，避免详情丢失。"""
        pnl = '{"records": [["2022-01-02", 2]]}'
        self._insert("acc", "B", '{"id":"B"}', pnl, 0.1)
        self._insert("acc", "B", None, pnl, 0.2)

        with self.engine.begin() as conn:
            Repository._ensure_local_unique_key(conn, table=self.SCRATCH)

        rows = self._rows("B")
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0].alpha_json)
        self.assertEqual(rows[0].prod_corr, 0.2)
        self.assertTrue(self._has_unique_key())

    def test_second_run_is_idempotent(self):
        """再次执行应检测到唯一键而立即返回，不重复归并。"""
        self._insert("acc", "C", '{"id":"C"}', '{"records": [["2022-01-03", 3]]}', 0.3)

        with self.engine.begin() as conn:
            Repository._ensure_local_unique_key(conn, table=self.SCRATCH)
            # 第二次调用不应抛错（ALTER 重复会报错，说明未正确短路）
            Repository._ensure_local_unique_key(conn, table=self.SCRATCH)

        self.assertEqual(len(self._rows("C")), 1)


if __name__ == "__main__":
    unittest.main()
