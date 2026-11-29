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


if __name__ == "__main__":
    unittest.main()
