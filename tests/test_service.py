"""服务层写入口基线测试：缓存回写与同步失败保护，仓储与平台请求均 mock。"""

import json
import unittest
from typing import Any, cast
from unittest.mock import Mock, patch

from brain_local_corr import auth
from brain_local_corr.algorithm import _compact_series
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
    cast(Any, service._repo).load_local_pc_references.return_value = {}
    service._account = "account"
    return service


class ServiceTests(unittest.TestCase):
    def test_cache_submitted_updates_cache_and_snapshot_together(self):
        alpha = {"id": "new-alpha", "settings": {"region": "USA"}, "stage": "OS"}
        service = make_service()
        cast(Any, service._repo).read_snapshot_ids.return_value = ["old-alpha"]

        with (
            patch.object(auth, "account_id", return_value="account"),
            patch.object(auth, "get_json", return_value=alpha),
            patch.object(auth, "fetch_pnl", return_value=pnl([1, 2])),
        ):
            result = service.cache_submitted("new-alpha", prod_corr=0.61)

        self.assertTrue(result["ok"])
        cast(Any, service._repo).ensure_schema.assert_called_once()
        cast(Any, service._repo).upsert_cached_alpha.assert_called_once()
        cached_alpha, cached_pnl = (
            cast(Any, service._repo).upsert_cached_alpha.call_args.args[1],
            cast(Any, service._repo).upsert_cached_alpha.call_args.args[3],
        )
        self.assertEqual(cached_alpha, "new-alpha")
        self.assertEqual(json.loads(json.dumps(cached_pnl)), pnl([1, 2]))
        cast(Any, service._repo).replace_snapshot.assert_called_once_with("account", ["old-alpha", "new-alpha"])

        personal = cast(Any, service._repo).upsert_prodmemo_personal.call_args.args
        self.assertEqual(personal[0], "account")
        self.assertEqual(personal[1], "USA")
        self.assertEqual(personal[2], "new-alpha")
        self.assertEqual(personal[5], 0.61)
        self.assertEqual(json.loads(json.dumps(personal[3]))["accountWqId"], "account")
        self.assertEqual(json.loads(json.dumps(personal[4]))["accountWqId"], "account")

    def test_sync_keeps_successful_downloads_without_publishing_incomplete_snapshot(self):
        service = make_service()
        cast(Any, service._repo).existing_cache_state.return_value = {}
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
        self.assertEqual(cast(Any, service._repo).upsert_sync_alpha.call_count, 1)
        self.assertEqual(cast(Any, service._repo).upsert_sync_alpha.call_args.args[1], "ready")
        cast(Any, service._repo).replace_snapshot.assert_not_called()

    def test_sync_noop_skips_writes_and_keeps_pool(self):
        """无新增/无 PnL 缺失且清单一致时，sync 应直接跳过写库与清池。"""
        service = make_service()
        alphas = {"a1": {"id": "a1", "settings": {"region": "CHN"}}}
        cast(Any, service._repo).existing_cache_state.return_value = {
            "a1": (json.dumps(alphas["a1"]), True)
        }
        cast(Any, service._repo).read_snapshot_ids.return_value = ["a1"]
        # 预置一个内存池，验证不会被清空
        service._pools["CHN"] = ({}, {}, [], "prodmemo_mysql")

        with (
            patch.object(auth, "account_id", return_value="account"),
            patch.object(auth, "submitted_alphas", return_value=alphas),
            patch.object(auth, "fetch_pnl") as fetch,
        ):
            result = service.sync(refresh=False)

        self.assertTrue(result["skipped"])
        fetch.assert_not_called()
        cast(Any, service._repo).upsert_sync_alpha.assert_not_called()
        cast(Any, service._repo).replace_snapshot.assert_not_called()
        self.assertIn("CHN", service._pools)

    def test_pool_merges_personal_pc_references_from_local_cache(self):
        """本地 PC 独立计算，不加入镜像的日期并集。"""
        service = make_service()
        shared = ({"settings": {"region": "USA"}}, pnl([0, 2, 6, 12]), 0.8)
        personal = ({"id": "known", "settings": {"region": "USA"}}, pnl([0, 1, 3, 6]), 0.9)
        cast(Any, service._repo).load_prodmemo_mysql.return_value = ({}, {}, [shared], 0, 1)
        cast(Any, service._repo).load_local_personal.return_value = (
            {"known": personal[0]},
            {"known": personal[1]},
            [personal],
        )

        alphas, pnls, references = service._ensure_pool("USA")

        self.assertEqual(references, [shared])
        cast(Any, service._repo).load_local_pc_references.return_value = {
            "USA": {"known": (_compact_series(personal[1]), 0.9)}
        }
        result = service.calculate("unseen", "USA", personal[1])
        self.assertEqual(result["prod_lower_bound"], 0.9)
        self.assertEqual(service.calculate("unseen", "USA", personal[1], include_local_pc=False)["prod_lower_bound"], 0.8)
        # 本地个人 Alpha 也应补成 peer
        self.assertIn("known", alphas)
        self.assertIn("known", pnls)
        cast(Any, service._repo).load_local_personal.assert_called_once_with("account", "USA")

    def test_pool_reloads_after_external_prodmemo_update(self):
        """已缓存的地区在桥接新增 Power Pool 和原地改 PC 后都必须看到新值。"""
        service = make_service()
        repo: Any = service._repo
        target = pnl([0, 1, 3, 6])
        old = {"id": "old", "settings": {"region": "CHN"}, "stage": "OS"}
        new = {"id": "new", "settings": {"region": "CHN"}, "stage": "OS",
               "classifications": [{"id": "POWER_POOL:POWER_POOL_ELIGIBLE"}]}
        old_curve = pnl([0, 3, 5, 6])
        revision = (1, 1, 10)
        repo.prodmemo_cache_revision.return_value = revision
        repo.load_prodmemo_mysql.return_value = ({"old": old}, {"old": old_curve}, [], 0, 0)
        first = service.calculate("target", "chn", target)
        self.assertEqual(first, {"pool": None, "self": -1.0, "prod_lower_bound": None})
        self.assertEqual(service.calculate("target", "CHN", target), first)
        self.assertEqual(repo.load_prodmemo_mysql.call_count, 1)

        for checksum, pc in [(20, 0.75), (21, 0.65)]:
            repo.prodmemo_cache_revision.return_value = (2, 2, checksum)
            repo.load_prodmemo_mysql.return_value = (
                {"old": old, "new": new}, {"old": old_curve, "new": target},
                [(new, target, pc)], 1, 0,
            )
            self.assertEqual(service.calculate("target", "CHN", target),
                             {"pool": 1.0, "self": 1.0, "prod_lower_bound": pc})
        self.assertEqual(repo.load_prodmemo_mysql.call_count, 3)
        repo.load_local_personal.assert_not_called()
        repo.load_local_pc_references.assert_called_once_with('account')

    def test_mirrored_calculation_is_isolated_from_local_writes(self):
        # 本地另存的 PC 曲线不能混入插件参考，哪怕本地 PC 更高。
        service = make_service()
        target = pnl([0, 1, 3, 6])
        peer = {"id": "peer", "settings": {"region": "CHN"}, "stage": "OS"}
        cast(Any, service._repo).load_prodmemo_mysql.return_value = (
            {"peer": peer}, {"peer": target}, [(peer, target, 0.69)], 1, 0
        )
        cast(Any, service._repo).load_local_pc_references.return_value = {
            "CHN": {"peer": (_compact_series(target), 0.9), "target": (_compact_series(target), 0.91)}
        }
        self.assertEqual(service.calculate("target", "CHN", target)["prod_lower_bound"], 0.69)
        service.save_pc("target", "chn", 0.91)
        self.assertEqual(service.calculate("target", "CHN", target)["prod_lower_bound"], 0.69)
        self.assertEqual(service.status()["pools"]["CHN"]["reference_count"], 1)
        cast(Any, service._repo).load_prodmemo_mysql.assert_called_once()

    def test_new_pc_tightens_only_the_bound_without_reloading_mirror(self):
        service = make_service()
        repo: Any = service._repo
        target = pnl([0, 1, 3, 6])
        peer = {"id": "p", "settings": {"region": "CHN"}, "stage": "OS",
                "classifications": ["POWER_POOL:POWER_POOL_ELIGIBLE"]}
        repo.load_prodmemo_mysql.return_value = (
            {"p": peer}, {"p": target}, [(peer, target, 0.51)], 1, 0
        )
        repo.local_cache_revision.return_value = 1
        base = service.calculate("a", "CHN", target)
        self.assertEqual(base, {"pool": 1.0, "self": 1.0, "prod_lower_bound": 0.51})
        repo.load_local_pc_references.return_value = {
            "CHN": {"saved": (_compact_series(pnl([0, 2, 6, 12])), 0.8)},
            "USA": {"wrong": (_compact_series(target), 0.99)}
        }
        repo.local_cache_revision.return_value = 2
        enhanced = service.calculate("a", "CHN", target)
        self.assertEqual(enhanced, dict(base, prod_lower_bound=0.8))
        self.assertEqual(service.calculate("a", "CHN", target, include_local_pc=False), base)
        self.assertEqual(service.calculate("saved", "CHN", target), base)
        repo.load_local_pc_references.return_value = {}
        repo.local_cache_revision.return_value = 3
        self.assertEqual(service.calculate("a", "CHN", target), base)
        repo.load_prodmemo_mysql.assert_called_once()

    def test_save_pc_matches_region_and_id_after_interleaved_calculations(self):
        service = make_service()
        self._empty_pool(service)
        first = pnl([0, 1, 3, 6])
        service.calculate("a", "CHN", first)
        service.calculate("b", "CHN", pnl([0, 2, 3, 7]))
        service.calculate("c", "GLB", pnl([0, 3, 5, 6]))
        for key, region in [("c", "CHN"), ("other", "GLB")]:
            with self.assertRaisesRegex(ValueError, "尚无目标"):
                service.save_pc(key, region, 0.8)
        cast(Any, service._repo).upsert_pc.assert_not_called()
        service.save_pc("a", "chn", 0.8)
        alpha = {"id": "a", "settings": {"region": "CHN"}}
        cast(Any, service._repo).upsert_pc.assert_called_once_with("account", "a", alpha, first, 0.8)
        cast(Any, service._repo).load_local_cache.return_value = ({}, {}, [(alpha, first, 0.8)])
        self.assertEqual(service.calculate("a", "CHN", first)["prod_lower_bound"], 0.8)
        self.assertEqual(service.status()["pools"]["GLB"]["reference_count"], 0)

    def test_change_during_load_is_detected_on_next_calculation(self):
        service = make_service()
        self._empty_pool(service)
        repo: Any = service._repo
        repo.prodmemo_cache_revision.return_value = (1, 1, 1)

        def load(account, region):
            repo.prodmemo_cache_revision.return_value = (1, 1, 2)
            return {}, {}, [], 0, 0

        repo.load_prodmemo_mysql.side_effect = load
        service._ensure_pool("CHN")
        service._ensure_pool("CHN")
        self.assertEqual(repo.load_prodmemo_mysql.call_count, 2)

    def test_calculate_prefers_fresh_database_pnl_over_process_cache(self):
        """浏览器同步了新 PnL 时，旧进程缓存不能覆盖数据库。"""
        service = make_service()
        old = pnl([0, 3, 5, 6])
        fresh = pnl([0, 1, 3, 6])
        service._pnl_cache[("CHN", "target")] = old
        cast(Any, service._repo).load_prodmemo_mysql.return_value = (
            {"peer": {"id": "peer", "stage": "OS", "settings": {"region": "CHN"}}},
            {"target": fresh, "peer": fresh},
            [],
            1,
            0,
        )

        result = service.calculate("target", "CHN")

        self.assertAlmostEqual(result["self"], 1.0)
        sampled = dict(old, downsampled=True)
        self.assertEqual(service.calculate("target", "CHN", sampled)["self"], 1.0)
        self.assertEqual(service.calculate("target", "CHN", old)["self"], -1.0)

    def test_pool_supplements_peers_when_prodmemo_personal_empty(self):
        """ProdMemo 个人镜像为空（sync 只写本地缓存）时，本地已提交 Alpha 必须补成 peer。"""
        service = make_service()
        shared = ({"settings": {"region": "CHN"}}, pnl([0, 2, 6, 12]), 0.8)
        cast(Any, service._repo).load_prodmemo_mysql.return_value = ({}, {}, [shared], 0, 684)
        local_alpha = {"id": "a1", "settings": {"region": "CHN"}, "stage": "OS"}
        cast(Any, service._repo).load_local_personal.return_value = (
            {"a1": local_alpha},
            {"a1": pnl([1, 2, 3, 4])},
            [],
        )

        alphas, pnls, references = service._ensure_pool("CHN")

        self.assertEqual(list(alphas), ["a1"])
        self.assertIn("a1", pnls)
        self.assertEqual(len(references), 1)

    def test_pool_skips_local_personal_when_prodmemo_pool_is_empty(self):
        """ProdMemo 无数据时回退到 local_correlation_cache 整池，不再重复合并个人。"""
        service = make_service()
        cast(Any, service._repo).load_prodmemo_mysql.return_value = ({}, {}, [], 0, 0)
        cast(Any, service._repo).load_local_cache.return_value = ({}, {}, [("ref", pnl([1, 2]), 0.7)])

        _alphas, _pnls, references = service._ensure_pool("USA")

        self.assertEqual(len(references), 1)
        cast(Any, service._repo).load_local_personal.assert_not_called()

    def _empty_pool(self, service: CorrelationService) -> None:
        cast(Any, service._repo).load_prodmemo_mysql.return_value = ({}, {}, [], 0, 0)
        cast(Any, service._repo).load_local_personal.return_value = ({}, {}, [])
        cast(Any, service._repo).load_local_cache.return_value = ({}, {}, [])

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
            assert service._session_created_at is not None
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
