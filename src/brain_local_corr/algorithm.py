"""本地相关性纯算法函数。

口径与旧实现逐行对齐：4 年时间窗、Pool/Self 分组、下界公式、4 位小数、
样本不足 / 非有限值返回 None。本模块不依赖数据库、会话或任何旧项目模块。
"""

from __future__ import annotations

import json
import math
from array import array
from bisect import bisect_right
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Any

import numpy as np
import pandas as pd

from .constants import POWER_POOL


@lru_cache(maxsize=8192)
def _pnl_day(date: str) -> int:
    # 同一地区数万条参考曲线重复使用交易日，加载时只解析每个日期一次。
    return datetime.strptime(date, "%Y-%m-%d").toordinal()


def _json_value(value):
    return json.loads(value) if isinstance(value, (str, bytes, bytearray)) else value


def _series(data: Any) -> pd.Series:
    if isinstance(data, tuple) and len(data) == 2 and all(isinstance(part, array) for part in data):
        dates, values = data
        return pd.Series(values, index=[datetime.fromordinal(day).strftime("%Y-%m-%d") for day in dates])
    if isinstance(data, pd.Series):
        return data
    if not isinstance(data, dict):
        raise ValueError("PnL 数据格式无效")
    values = {}
    for row in data.get("records", []):
        if not isinstance(row, list) or len(row) < 2 or row[1] is None:
            continue
        try:
            date = str(row[0])[:10]
            _pnl_day(date)
            value = float(row[1])
            if math.isfinite(value):
                values[date] = value
        except (ValueError, TypeError):
            continue
    return pd.Series(values, dtype=float).sort_index()


def _compact_series(data: Any) -> tuple[array[Any], array[Any]]:
    if isinstance(data, tuple) and len(data) == 2 and all(isinstance(part, array) for part in data):
        return data
    if not isinstance(data, (dict, pd.Series)):
        raise ValueError("PnL 数据格式无效")
    values = {}
    records: list[Any] = (
        [[date, value] for date, value in data.items()] if isinstance(data, pd.Series) else data.get("records", [])
    )
    for row in records:
        if not isinstance(row, list) or len(row) < 2 or row[1] is None:
            continue
        try:
            day = _pnl_day(str(row[0])[:10])
            value = float(row[1])
            if math.isfinite(value):
                values[day] = value
        except (ValueError, TypeError):
            continue
    days = array("i", sorted(values))
    pnl_values = array("d", (values[day] for day in days))
    return days, pnl_values


def _aligned_returns(series, dates, start, end):
    source_dates, source_values = series
    source_dates = np.frombuffer(source_dates, dtype=np.int32)
    source_values = np.frombuffer(source_values, dtype=np.float64)
    positions = np.searchsorted(source_dates, dates, side="right") - 1
    aligned = np.full(len(dates), np.nan)
    valid = positions >= 0
    aligned[valid] = source_values[positions[valid]]
    returns = np.diff(aligned, prepend=np.nan)
    return returns[(dates > start) & (dates <= end)]


def _pearson(left, right):
    valid = np.isfinite(left) & np.isfinite(right)
    if valid.sum() < 2:
        return None
    x = left[valid]
    y = right[valid]
    covariance = len(x) * np.dot(x, y) - x.sum() * y.sum()
    variance_x = len(x) * np.dot(x, x) - x.sum() ** 2
    variance_y = len(y) * np.dot(y, y) - y.sum() ** 2
    denominator = math.sqrt(max(0, variance_x * variance_y))
    return covariance / denominator if denominator else None


def calculate(target_pnl, target_id, region, alphas, pnls, references=(), *, local_pc=None):
    target = _compact_series(target_pnl)
    if len(target[0]) < 2 or not region:
        raise ValueError("目标 Alpha 地区或 PnL 不足")
    region = region.upper()
    peers = {
        key: alpha
        for key, alpha in alphas.items()
        if key != target_id
        and str((alpha.get("settings") or {}).get("region") or "").upper() == region
        and key in pnls
    }
    pools = []
    self_peers = []
    for key, alpha in peers.items():
        classes = [item.get("id") if isinstance(item, dict) else item for item in (alpha.get("classifications") or [])]
        is_pool = POWER_POOL in classes
        if is_pool:
            pools.append(_compact_series(pnls[key]))
        if alpha.get("stage") == "OS" or is_pool:
            self_peers.append(_compact_series(pnls[key]))
    refs = []
    known_ids = set()
    for alpha, pnl, pc in references:
        if str((alpha.get("settings") or {}).get("region") or "").upper() == region:
            refs.append((_compact_series(pnl), pc))
            if alpha.get("id"):
                known_ids.add(alpha["id"])
    end_dt = datetime.fromordinal(target[0][-1])
    try:
        start = end_dt.replace(year=end_dt.year - 4)
    except ValueError:
        start = end_dt.replace(year=end_dt.year - 4, day=28) + timedelta(days=1)
    start = start.toordinal()
    end = target[0][-1]

    # 本地实测 PC 只补充下界。按目标交易日检查完整性，剔除错配、重复和目标自身。
    # 不能把补充曲线的日期并入镜像日历，否则旧参考的前向填充也会改变。
    extra = []
    if local_pc:
        begin = bisect_right(target[0], start)
        target_days = target[0][begin:]
        for key, (curve, pc) in local_pc.items():
            if key == target_id or key in known_ids or not math.isfinite(pc) or not -1 <= pc <= 1:
                continue
            days = curve[0]
            first = bisect_right(days, start)
            if (begin and not first) or days[first:bisect_right(days, end)] != target_days:
                continue
            if key in pnls and _compact_series(pnls[key]) != curve:
                continue
            extra.append((curve, pc))

    def correlations(items, supplements=()):
        curves = [target, *items]
        dates = np.array(sorted({day for days, _ in curves for day in days}), dtype=np.int32)
        target_returns = _aligned_returns(target, dates, start, end)
        return [_pearson(target_returns, _aligned_returns(item, dates, start, end))
                for item in (*items, *supplements)]

    pool = [round(v, 4) for v in correlations(pools) if v is not None and math.isfinite(v)]
    self_corr = [round(v, 4) for v in correlations(self_peers) if v is not None and math.isfinite(v)]
    prod_corrs = correlations([item for item, _ in refs], [item for item, _ in extra])
    refs.extend(extra)
    bounds = []
    for corr, (_, pc) in zip(prod_corrs, refs):
        if corr is None or not math.isfinite(corr) or not math.isfinite(pc):
            continue
        corr = max(-1.0, min(1.0, corr))
        pc = max(-1.0, min(1.0, pc))
        lower = corr * pc - math.sqrt(max(0, 1 - pc * pc)) * math.sqrt(max(0, 1 - corr * corr))
        bounds.append(round(max(-1.0, min(1.0, lower)), 4))
    return {
        "pool": max(pool) if pool else None,
        "self": max(self_corr) if self_corr else None,
        "prod_lower_bound": max(bounds) if bounds else None,
    }
