"""BRAIN 平台会话与请求层。

独立复制旧实现的登录、退避重试、401 刷新与会话有效性逻辑；
不依赖旧项目的 GUI 会话管理器。
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timedelta

import requests
import urllib3

from .constants import (
    ALPHA_LIST_EXCLUDED_STATUS,
    ALPHA_LIST_PATH,
    AUTH_PATH,
    CONSULTANT_SUMMARY_PATH,
    PNL_RECORDS_PATH,
    API,
)


def create_session(email: str, password: str) -> requests.Session | None:
    """使用 HTTP Basic 登录 BRAIN，返回已认证会话；失败返回 None。"""
    session = requests.Session()
    session.auth = (email, password)
    try:
        _authenticate(session)
        return session
    except requests.exceptions.RequestException:
        return None


def _authenticate(session: requests.Session) -> requests.Response:
    try:
        response = session.post(f"{API}{AUTH_PATH}", timeout=30)
        response.raise_for_status()
        return response
    except requests.exceptions.SSLError as exc:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        session.verify = False
        response = session.post(f"{API}{AUTH_PATH}", timeout=30, verify=False)
        response.raise_for_status()
        return response


def get_json(session, url, *, log=None, refresh_session=None, **kwargs):
    active_session = session
    for attempt in range(4):
        wait = 2 ** attempt
        try:
            response = active_session.get(url, timeout=30, **kwargs)
        except (requests.Timeout, requests.ConnectionError) as exc:
            reason = type(exc).__name__
        else:
            reason = f"HTTP {response.status_code}"
            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError:
                    # BRAIN 可能在数据准备期间返回 HTTP 200 和空响应体。
                    reason += "，响应为空或不是有效 JSON"
            elif response.status_code == 401 and refresh_session is not None:
                if attempt == 3:
                    response.raise_for_status()
                try:
                    active_session = refresh_session()
                    if active_session is None:
                        raise RuntimeError("session 刷新未返回有效会话")
                except Exception as exc:
                    reason += f"，session 刷新失败: {exc}"
                else:
                    if log is not None:
                        log(f"{url} 返回 HTTP 401，刷新 BRAIN session 后重试 ({attempt + 1}/3)")
                    continue
            elif response.status_code not in (202, 204, 408, 429, 500, 502, 503, 504):
                response.raise_for_status()
            try:
                retry_after = float(response.headers.get("Retry-After", "0"))
            except ValueError:
                retry_after = 0
            if math.isfinite(retry_after):
                wait = max(wait, retry_after)
        if attempt < 3:
            if log is not None:
                log(f"{url} 返回 {reason}，{wait:g} 秒后重试 ({attempt + 1}/3)")
            time.sleep(wait)
    raise RuntimeError(f"{url} 重试后仍不可用：{reason}")


def account_id(session, *, log=None) -> str:
    result = get_json(session, f"{API}{CONSULTANT_SUMMARY_PATH}", log=log)
    account = str((result.get("leaderboard") or {}).get("user") or "").strip()
    if not account:
        raise ValueError("无法识别当前 BRAIN 账号")
    return account


def submitted_alphas(session, cancel_event=None, *, log=None, refresh_session=None):
    alphas = {}
    before = None
    while True:
        window = []
        for offset in range(0, 1000, 100):
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("已取消")
            params = {
                "limit": 100,
                "offset": offset,
                "order": "-dateSubmitted",
                "hidden": "false",
                "status!": ALPHA_LIST_EXCLUDED_STATUS,
            }
            if before:
                params["dateSubmitted<"] = before
            page = get_json(
                session,
                f"{API}{ALPHA_LIST_PATH}",
                log=log,
                refresh_session=refresh_session,
                params=params,
                headers={"accept": "application/json;version=4.0"},
            )
            if not isinstance(page, dict) or not isinstance(page.get("results"), list) or not isinstance(page.get("count"), int):
                raise ValueError("已提交 Alpha 列表格式无效")
            count = page["count"]
            rows = page["results"]
            if not rows and offset < min(count, 1000):
                raise ValueError("已提交 Alpha 列表分页不完整")
            window.extend(rows)
            for alpha in rows:
                if alpha.get("id") and alpha.get("dateSubmitted") and alpha.get("status") != "UNSUBMITTED":
                    alphas[alpha["id"]] = alpha
            if log is not None:
                log(f"本页返回 {len(rows)} 条，已收集 {len(alphas)} 条已提交 Alpha")
            if offset + len(rows) >= min(count, 1000):
                break
        if count <= 1000:
            return alphas
        dates = [datetime.fromisoformat(str(a["dateSubmitted"]).replace("Z", "+00:00")) for a in window if a.get("dateSubmitted")]
        if not dates:
            raise ValueError("已提交 Alpha 时间分页缺少时间")
        next_before = (min(dates) + timedelta(milliseconds=1)).isoformat()
        if next_before == before:
            raise ValueError("已提交 Alpha 时间分页无法前进")
        before = next_before


def fetch_pnl(session, alpha_id, *, log=None, refresh_session=None):
    data = get_json(
        session,
        f"{API}{PNL_RECORDS_PATH.format(alpha_id=alpha_id)}",
        log=log,
        refresh_session=refresh_session,
        headers={"accept": "application/json;version=2.0"},
    )
    if not isinstance(data, dict) or len(data.get("records") or []) < 2:
        raise ValueError(f"{alpha_id} PnL 数据不足")
    return data
