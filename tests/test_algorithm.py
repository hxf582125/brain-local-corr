"""算法口径基线测试，平移自旧 test_local_correlation.py 中与快照无关的用例。"""

import unittest

from brain_local_corr.algorithm import calculate, _compact_series


def pnl(values):
    return {"records": [[f"2022-01-0{index + 1}", value] for index, value in enumerate(values)]}


class AlgorithmTests(unittest.TestCase):
    def test_pool_and_self_match_signed_pearson_correlation(self):
        alphas = {
            "peer": {
                "settings": {"region": "USA"},
                "classifications": ["POWER_POOL:POWER_POOL_ELIGIBLE"],
                "stage": "OS",
            }
        }
        result = calculate(
            pnl([0, 1, 3, 6]), "target", "USA", alphas, {"peer": pnl([0, 2, 6, 12])}
        )
        self.assertEqual(result["pool"], 1.0)
        self.assertEqual(result["self"], 1.0)

    def test_prod_lower_bound_uses_known_platform_pc_and_region(self):
        reference = ({"settings": {"region": "USA"}}, pnl([0, 2, 6, 12]), 0.75)
        result = calculate(pnl([0, 1, 3, 6]), "target", "USA", {}, {}, [reference])
        self.assertEqual(result["prod_lower_bound"], 0.75)

    def test_incomplete_or_conflicting_local_references_cannot_change_mirror(self):
        target = pnl([0, 1, 3, 6, 10])
        peer = {"id": "p", "settings": {"region": "USA"}}
        refs = [(peer, pnl([0, 4, 5, 6, 9]), 0.7)]
        pnls = {"conflict": pnl([0, 5, 4, 9, 10])}
        base = calculate(target, "a", "USA", {}, pnls, refs)
        extra = {
            "a": (_compact_series(target), 1.0),
            "p": (_compact_series(target), 1.0),
            "conflict": (_compact_series(target), 1.0),
            "short": (_compact_series(pnl([0, 1, 3])), 1.0),
            "invalid": (_compact_series(target), float("nan")),
            "new_day": (_compact_series({"records": target["records"] + [["2021-12-30", 0]]}), 1.0),
        }
        self.assertEqual(calculate(target, "a", "USA", {}, pnls, refs, local_pc=extra), base)

    def test_shared_prod_dates_do_not_change_personal_self_correlation(self):
        target = {"records": [["2022-01-01", 0], ["2022-01-03", 1], ["2022-01-04", 3], ["2022-01-05", 8]]}
        peer = {"records": [["2022-01-01", 0], ["2022-01-03", 5], ["2022-01-04", 8], ["2022-01-05", 9]]}
        shared = ({"settings": {"region": "USA"}}, {
            "records": [["2022-01-01", 0], ["2022-01-02", 7], ["2022-01-03", 7],
                         ["2022-01-04", 7], ["2022-01-05", 7]],
        }, 0.8)
        alphas = {"peer": {"settings": {"region": "USA"}, "stage": "OS"}}
        base = calculate(target, "target", "USA", alphas, {"peer": peer})
        with_shared = calculate(target, "target", "USA", alphas, {"peer": peer}, [shared])
        self.assertEqual(base["self"], with_shared["self"])


if __name__ == "__main__":
    unittest.main()
