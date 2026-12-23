"""用当前连接的临时表模拟插件桥接，断开连接不保留测试数据。"""

import os
import unittest
from contextlib import nullcontext
from unittest.mock import Mock

from sqlalchemy import text

from brain_local_corr.config import load_config
from brain_local_corr.repository import _LOCAL_CACHE_DDL, _PRODMEMO_CACHE_DDL
from brain_local_corr.service import CorrelationService


@unittest.skipUnless(os.getenv("BRAIN_TEST_MYSQL") == "1", "需要真实 MySQL")
class MirrorIntegrationTests(unittest.TestCase):
    def test_running_service_tracks_snapshot_and_in_place_edits(self):
        service = CorrelationService(load_config())
        self.addCleanup(service.close)
        service._account = "test_owner"
        repo = service._repo
        engine = repo.engine
        self.addCleanup(engine.dispose)
        with engine.begin() as conn:
            for ddl in (_LOCAL_CACHE_DDL, _PRODMEMO_CACHE_DDL):
                conn.execute(text(ddl.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMPORARY TABLE")))
            # 所有读写必须在同一连接上，以免访问同名正式表。
            repo.engine = Mock()
            repo.engine.connect.return_value = nullcontext(conn)
            repo.engine.begin.return_value = nullcontext(conn)
            target = {"records": [["2023-01-03", 0], ["2023-01-04", 1], ["2023-01-05", 3], ["2023-01-06", 6]]}
            inverse = {"records": [["2023-01-03", 0], ["2023-01-04", 3], ["2023-01-05", 5], ["2023-01-06", 6]]}

            def write(key, curve, pc, owner="test_owner", region="CHN"):
                alpha = {"id": key, "settings": {"region": region}, "stage": "OS", "submitted": True,
                         "classifications": ["POWER_POOL:POWER_POOL_ELIGIBLE"] if key == "pp" else []}
                repo.upsert_prodmemo_personal(owner, region, key, alpha, curve, pc)

            def read():
                return service.calculate("test", "CHN", target)

            write("os", inverse, None)
            self.assertEqual(read(), {"pool": None, "self": -1.0, "prod_lower_bound": None})
            previous = service._pools["CHN"]
            write("pp", target, 1, owner="other")
            write("pp", target, 1, region="USA")
            self.assertIsNone(read()["pool"])
            self.assertIs(service._pools["CHN"], previous)
            write("pp", target, 0.8)
            self.assertEqual(read(), {"pool": 1.0, "self": 1.0, "prod_lower_bound": 0.8})
            write("pp", inverse, 0.8)
            self.assertEqual(read()["pool"], -1.0)
            where = " WHERE account_id='test_owner' AND region='CHN' AND alpha_id='pp'"
            conn.execute(text("UPDATE prodmemo_mysql_cache SET source_hash='v1'" + where))
            read()
            previous = service._pools["CHN"]
            conn.execute(text("UPDATE prodmemo_mysql_cache SET source_hash='v2'" + where))
            read()
            self.assertIsNot(service._pools["CHN"], previous)
            conn.execute(text("UPDATE prodmemo_mysql_cache SET prod_corr=0.6" + where))
            self.assertEqual(read()["prod_lower_bound"], -0.6)
            write("pp", target, 0.6)
            self.assertIsNone(conn.execute(text("SELECT source_hash FROM prodmemo_mysql_cache" + where)).scalar_one())
            self.assertEqual(read()["pool"], 1.0)
            conn.execute(text("DELETE FROM prodmemo_mysql_cache" + where))
            self.assertIsNone(read()["pool"])
            write("shared", target, 0.9, owner="")
            self.assertEqual(read(), {"pool": None, "self": -1.0, "prod_lower_bound": 0.9})

            # 另一进程写入、修正、串写以及删除时，不能重新加载大镜像或污染其日期。
            previous = service._pools["CHN"]

            def save(key, pc, curve=target, region="CHN", owner="test_owner"):
                alpha = {"id": key, "settings": {"region": region}}
                repo.upsert_pc(owner, key, alpha, curve, pc)

            save("bad", 1.0, dict(target, alphaId="wrong"))
            save("sample", 1.0, dict(target, downsampled=True))
            save("foreign", 1.0, owner="other")
            save("wrong-account", 1.0, dict(target, accountWqId="other"))
            self.assertEqual(read()["prod_lower_bound"], 0.9)
            save("valid", 0.98)
            self.assertEqual(read(), {"pool": None, "self": -1.0, "prod_lower_bound": 0.98})
            self.assertEqual(service.calculate("test", "CHN", target, include_local_pc=False)["prod_lower_bound"], 0.9)
            self.assertEqual(service.calculate("valid", "CHN", target)["prod_lower_bound"], 0.9)
            save("valid", 0.97)
            self.assertEqual(read()["prod_lower_bound"], 0.97)
            save("ambiguous", 0.96, region="USA")
            self.assertEqual(read()["prod_lower_bound"], 0.9)
            conn.execute(text("DELETE FROM local_correlation_cache WHERE alpha_id='ambiguous'"))
            self.assertEqual(read()["prod_lower_bound"], 0.97)
            conn.execute(text("DELETE FROM local_correlation_cache WHERE alpha_id='valid'"))
            self.assertEqual(read()["prod_lower_bound"], 0.9)
            self.assertIs(service._pools["CHN"], previous)
