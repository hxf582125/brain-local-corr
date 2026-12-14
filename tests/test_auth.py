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
        # 200+空 body 是「数据准备中」：Retry-After 只作下界，实际等待取准备期阶梯（≥5s）。
        sleep.assert_called_once_with(5.0)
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


    def test_remaining_quota_header_aliases(self):
        """平台限流余量头存在多种命名，都应能解析为整数。"""
        for name in ("Remaining-Hour", "X-RateLimit-Remaining-Hour", "RateLimit-Remaining"):
            self.assertEqual(auth._remaining_quota({name: "42"}), 42)
        self.assertIsNone(auth._remaining_quota({}))

    def test_429_zero_remaining_refreshes_session_then_succeeds(self):
        """429 且小时配额为 0（失效 token 掉进匿名桶）：先重建会话再重试。"""
        limited = Response()
        limited.status_code = 429
        limited.url = f"{auth.API}/alphas/alpha/recordsets/pnl"
        limited.headers["Remaining-Hour"] = "0"
        limited._content = b"API rate limit exceeded"
        ready = Response()
        ready.status_code = 200
        ready._content = b'{"records": [["2022-01-01", 1], ["2022-01-02", 2]]}'

        initial, refreshed, refresh, log = Mock(), Mock(), Mock(), Mock()
        initial.get.return_value = limited
        refreshed.get.return_value = ready
        refresh.return_value = refreshed

        with patch.object(auth.time, "sleep"):
            result = auth.fetch_pnl(initial, "alpha", log=log, refresh_session=refresh)

        self.assertEqual(result, pnl([1, 2]))
        self.assertEqual(initial.get.call_count, 1)
        self.assertEqual(refreshed.get.call_count, 1)
        refresh.assert_called_once()

    def test_429_rate_limit_body_without_quota_header_refreshes_session(self):
        """余量头缺失但 body 明确是限流文本，同样判定为会话失效类 429 并重建。"""
        limited = Response()
        limited.status_code = 429
        limited.url = f"{auth.API}/alphas/alpha/recordsets/pnl"
        limited._content = b"API rate limit exceeded"
        ready = Response()
        ready.status_code = 200
        ready._content = b'{"records": [["2022-01-01", 1], ["2022-01-02", 2]]}'

        initial, refreshed, refresh = Mock(), Mock(), Mock()
        initial.get.return_value = limited
        refreshed.get.return_value = ready
        refresh.return_value = refreshed

        with patch.object(auth.time, "sleep"):
            result = auth.fetch_pnl(initial, "alpha", refresh_session=refresh)

        self.assertEqual(result, pnl([1, 2]))
        refresh.assert_called_once()

    def test_429_positive_quota_does_not_refresh_session(self):
        """配额仍有余量的普通 429 不重建会话，按限流退避后快速失败。"""
        responses = []
        for _ in range(auth._MAX_RETRIES):
            response = Response()
            response.status_code = 429
            response.url = f"{auth.API}/alphas/alpha/recordsets/pnl"
            response.headers["Remaining-Hour"] = "1887"
            response._content = b"slow down"
            responses.append(response)
        session, refresh, log = Mock(), Mock(), Mock()
        session.get.side_effect = responses

        with patch.object(auth.time, "sleep"):
            with self.assertRaises(auth.UpstreamRateLimited):
                auth.get_json(session, f"{auth.API}/alphas/alpha/recordsets/pnl", log=log, refresh_session=refresh)

        refresh.assert_not_called()
        self.assertEqual(session.get.call_count, auth._MAX_RETRIES)


if __name__ == "__main__":
    unittest.main()
