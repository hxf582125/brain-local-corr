"""请求重试与 401 刷新基线测试，平移自旧用例。"""

import unittest
from unittest.mock import Mock, patch

from requests import Response

from brain_local_corr import auth


def pnl(values):
    return {"records": [[f"2022-01-0{index + 1}", value] for index, value in enumerate(values)]}


class AuthTests(unittest.TestCase):
    def test_fetch_pnl_retries_empty_200_and_respects_retry_after(self):
        pending, ready = Response(), Response()
        pending.status_code = ready.status_code = 200
        pending._content = b""
        pending.headers["Retry-After"] = "3.5"
        ready._content = b'{"records": [["2022-01-01", 1], ["2022-01-02", 2]]}'
        session, log = Mock(), Mock()
        session.get.side_effect = [pending, ready]

        with patch.object(auth.time, "sleep") as sleep:
            result = auth.fetch_pnl(session, "alpha", log=log)

        self.assertEqual(result, pnl([1, 2]))
        self.assertEqual(session.get.call_count, 2)
        sleep.assert_called_once_with(3.5)
        self.assertIn("HTTP 200", log.call_args.args[0])
        self.assertIn("/alphas/alpha/recordsets/pnl", log.call_args.args[0])

    def test_429_retry_after_is_capped_and_gives_up(self):
        responses = []
        for _ in range(auth._MAX_RETRIES):
            response = Response()
            response.status_code = 429
            response.url = f"{auth.API}/alphas/alpha/recordsets/pnl"
            response.headers["Retry-After"] = "2347"
            responses.append(response)
        session, log = Mock(), Mock()
        session.get.side_effect = responses

        with patch.object(auth.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "重试后仍不可用"):
                auth.get_json(session, f"{auth.API}/alphas/alpha/recordsets/pnl", log=log)

        self.assertEqual(session.get.call_count, auth._MAX_RETRIES)
        # 平台给出几千秒的 Retry-After，等待必须封顶到 _RETRY_CAP_SECONDS，不能照睡。
        waited = [call.args[0] for call in sleep.call_args_list]
        self.assertTrue(waited)
        self.assertTrue(all(w <= auth._RETRY_CAP_SECONDS for w in waited))

    def test_fetch_pnl_retries_401_three_times_with_refreshed_session(self):
        unauthorized = []
        for _ in range(4):
            response = Response()
            response.status_code = 401
            response.url = f"{auth.API}/alphas/alpha/recordsets/pnl"
            unauthorized.append(response)
        initial_session, refreshed_session, refresh, log = Mock(), Mock(), Mock(), Mock()
        initial_session.get.return_value = unauthorized[0]
        refreshed_session.get.side_effect = unauthorized[1:]
        refresh.return_value = refreshed_session

        with self.assertRaisesRegex(auth.requests.HTTPError, "401 Client Error"):
            auth.fetch_pnl(initial_session, "alpha", log=log, refresh_session=refresh)

        self.assertEqual(initial_session.get.call_count, 1)
        self.assertEqual(refreshed_session.get.call_count, 3)
        self.assertEqual(refresh.call_count, 3)
        self.assertEqual(log.call_count, 3)


if __name__ == "__main__":
    unittest.main()
