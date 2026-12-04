"""服务层写入口基线测试：缓存回写与同步失败保护，仓储与平台请求均 mock。"""

import json
import unittest
from unittest.mock import Mock, patch

from brain_local_corr import auth
from brain_local_corr.config import AppConfig, BrainConfig, DatabaseConfig
from brain_local_corr.service import CorrelationService


def pnl(values):
    return {"records": [[f"2022-01-0{index + 1}", value] for index, value in enumerate(values)]}


def make_service() -> CorrelationService:
    config = AppConfig(
        db=DatabaseConfig(host="localhost", port=3306, user="root", password="x", name="brain_local"),
        brain=BrainConfig(email="", password=""),
        service_host="0.0.0.0",
        service_port=8900,
        log_level="INFO",
    )
    service = CorrelationService(config, session=Mock())
    service._repo = Mock()
    service._account = "account"
    return service


class ServiceTests(unittest.TestCase):
    def test_cache_submitted_updates_cache_and_snapshot_together(self):
        alpha = {"id": "new-alpha", "settings": {"region": "USA"}, "stage": "OS"}
        service = make_service()
        service._repo.read_snapshot_ids.return_value = ["old-alpha"]

        with (
            patch.object(auth, "account_id", return_value="account"),
            patch.object(auth, "get_json", return_value=alpha),
            patch.object(auth, "fetch_pnl", return_value=pnl([1, 2])),
        ):
            result = service.cache_submitted("new-alpha", prod_corr=0.61)

        self.assertTrue(result["ok"])
        service._repo.ensure_schema.assert_called_once()
        service._repo.upsert_cached_alpha.assert_called_once()
        cached_alpha, cached_pnl = (
            service._repo.upsert_cached_alpha.call_args.args[1],
            service._repo.upsert_cached_alpha.call_args.args[3],
        )
        self.assertEqual(cached_alpha, "new-alpha")
        self.assertEqual(json.loads(json.dumps(cached_pnl)), pnl([1, 2]))
        service._repo.replace_snapshot.assert_called_once_with("account", ["old-alpha", "new-alpha"])

        personal = service._repo.upsert_prodmemo_personal.call_args.args
        self.assertEqual(personal[0], "account")
        self.assertEqual(personal[1], "USA")
        self.assertEqual(personal[2], "new-alpha")
        self.assertEqual(personal[5], 0.61)
        self.assertEqual(json.loads(json.dumps(personal[3]))["accountWqId"], "account")
        self.assertEqual(json.loads(json.dumps(personal[4]))["accountWqId"], "account")

    def test_sync_keeps_successful_downloads_without_publishing_incomplete_snapshot(self):
        service = make_service()
        alphas = {key: {"id": key} for key in ("unavailable", "ready")}

        with (
            patch.object(auth, "account_id", return_value="account"),
            patch.object(auth, "submitted_alphas", return_value=alphas),
            patch.object(auth, "fetch_pnl", side_effect=[RuntimeError("empty"), pnl([1, 2])]) as fetch,
        ):
            with self.assertRaisesRegex(RuntimeError, "unavailable"):
                service.sync(refresh=True)

        self.assertEqual(fetch.call_count, 2)
        self.assertEqual([call.args[1] for call in fetch.call_args_list], list(alphas))
        self.assertEqual(service._repo.upsert_sync_alpha.call_count, 1)
        self.assertEqual(service._repo.upsert_sync_alpha.call_args.args[1], "ready")
        service._repo.replace_snapshot.assert_not_called()

    def test_pool_merges_personal_pc_references_from_local_cache(self):
        """平台实测 PC 回写落在 local_correlation_cache，这一路必须并入参考池。

        漏掉会让参考池变小、下界被系统性低估，预筛精度下降。
        """
        service = make_service()
        shared = ({"settings": {"region": "USA"}}, pnl([0, 2, 6, 12]), 0.8)
        personal = ({"id": "known", "settings": {"region": "USA"}}, pnl([0, 1, 3, 6]), 0.9)
        service._repo.load_prodmemo_mysql.return_value = ({}, {}, [shared], 0, 1)
        service._repo.load_personal_pc_references.return_value = [personal]

        alphas, pnls, references = service._ensure_pool("USA")

        self.assertEqual(len(references), 2)
        self.assertIn(personal, references)
        self.assertIn(shared, references)
        service._repo.load_personal_pc_references.assert_called_once_with("account", "USA")

    def test_pool_skips_personal_references_when_prodmemo_pool_is_empty(self):
        """ProdMemo 无数据时回退到 local_correlation_cache 整池，不再重复合并个人参考。"""
        service = make_service()
        service._repo.load_prodmemo_mysql.return_value = ({}, {}, [], 0, 0)
        service._repo.load_local_cache.return_value = ({}, {}, [("ref", pnl([1, 2]), 0.7)])

        _alphas, _pnls, references = service._ensure_pool("USA")

        self.assertEqual(len(references), 1)
        service._repo.load_personal_pc_references.assert_not_called()

    def _empty_pool(self, service: CorrelationService) -> None:
        service._repo.load_prodmemo_mysql.return_value = ({}, {}, [], 0, 0)
        service._repo.load_personal_pc_references.return_value = []
        service._repo.load_local_cache.return_value = ({}, {}, [])

    def test_calculate_uses_provided_pnl_without_fetching_upstream(self):
        """调用方传入有效 PnL 时直接计算，不再回源平台。"""
        service = make_service()
        self._empty_pool(service)

        with patch.object(auth, "fetch_pnl") as fetch:
            result = service.calculate("new-alpha", "USA", pnl=pnl([1, 2, 3, 4]))

        fetch.assert_not_called()
        self.assertIn("pool", result)
        self.assertIn("self", result)
        self.assertIn("prod_lower_bound", result)

    def test_calculate_caches_fetched_pnl_in_memory_without_refetch(self):
        """回源成功的 PnL 进进程内缓存，一批内重复预检不再回源。"""
        service = make_service()
        self._empty_pool(service)

        with patch.object(auth, "fetch_pnl", return_value=pnl([1, 2, 3, 4])) as fetch:
            service.calculate("alpha-1", "USA")
            service.calculate("alpha-1", "USA")

        self.assertEqual(fetch.call_count, 1)

    def test_calculate_circuits_after_rate_limited_and_skips_refetch(self):
        """回源撞 429 后进入短 TTL 熔断，冷却期内重复预检不再回源。"""
        service = make_service()
        self._empty_pool(service)

        with patch.object(auth, "fetch_pnl", side_effect=auth.UpstreamRateLimited("HTTP 429")) as fetch:
            with self.assertRaises(auth.UpstreamRateLimited):
                service.calculate("alpha-2", "USA")
            with self.assertRaises(auth.UpstreamRateLimited):
                service.calculate("alpha-2", "USA")

        self.assertEqual(fetch.call_count, 1)

    def test_session_rebuilt_after_ttl(self):
        """自建会话超过 TTL 后，下次取用前主动重建，不等被动 401/429。"""
        config = AppConfig(
            db=DatabaseConfig(host="localhost", port=3306, user="root", password="x", name="brain_local"),
            brain=BrainConfig(email="e", password="p", session_ttl_seconds=60),
            service_host="0.0.0.0",
            service_port=8900,
            log_level="INFO",
        )
        service = CorrelationService(config)
        service._repo = Mock()
        s1, s2 = Mock(), Mock()
        with patch.object(auth, "create_session", side_effect=[s1, s2]) as create:
            first = service._get_session()
            service._session_created_at -= 3600  # 拨到 TTL 之外
            second = service._get_session()

        self.assertIs(first, s1)
        self.assertIs(second, s2)
        self.assertEqual(create.call_count, 2)
        service.close()

    def test_external_session_is_not_managed_by_ttl(self):
        """注入的外部会话生命周期归调用方，服务端不按 TTL 重建。"""
        service = make_service()  # 注入 Mock 外部会话
        service._session_created_at = None
        external = service._get_session()
        self.assertIs(external, service._external_session)


if __name__ == "__main__":
    unittest.main()
