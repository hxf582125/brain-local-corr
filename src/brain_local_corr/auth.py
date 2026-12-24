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


class UpstreamUnavailable(RuntimeError):
    """上游 BRAIN 不可用（网络/超时/5xx/登录失败等），上层按 502 处理。"""


class UpstreamRateLimited(UpstreamUnavailable):
    """上游 BRAIN 限流（429）。调用方应退避后重试或走降级，不要当作硬失败。"""


# 重试次数与单次请求超时：对齐旧本地实现的 4 次退避 / 30s 超时。
_MAX_RETRIES = 4
_REQUEST_TIMEOUT = 30.0
# 429/5xx 等待封顶：平台 Retry-After 可能给出几千秒，同步请求不能照睡，
# 超过封顶就按不可用快速失败，交由上层降级，避免挂到客户端读超时。
_RETRY_CAP_SECONDS = 30.0
# 数据准备期（HTTP 200 + 空 body）单独退避：BRAIN 对新 alpha 的 PnL 是首次访问时
# 现算的，准备期常见 10–60s；原先按普通重试 1/2/4s 等待，7s 就放弃，导致新候选
# 全判「无样本」（2026-12-13 r701–710 实测）。此路径不占普通重试次数，总等待
# 封顶 60s（5/10/15/15/15），给客户端 90s 预算留出 calc 余量。
_PREPARE_MAX_RETRIES = 5
_PREPARE_WAIT_SECONDS = 5.0
_PREPARE_WAIT_CAP = 15.0


# 平台限流余量响应头存在多种命名（匿名桶 / 账号桶、是否带 X- 前缀），逐一尝试。
_QUOTA_HEADER_NAMES = (
    "Remaining-Hour",
    "X-RateLimit-Remaining-Hour",
    "RateLimit-Remaining-Hour",
    "RateLimit-Remaining",
    "X-RateLimit-Remaining",
)


def _remaining_quota(headers) -> int | None:
    """读取小时配额余量；响应头缺失或不可解析时返回 None。"""
    for name in _QUOTA_HEADER_NAMES:
        value = headers.get(name)
        if value is not None:
            try:
                return int(float(value))
            except (TypeError, ValueError):
                continue
    return None


def _body_excerpt(response, limit: int = 200) -> str:
    """安全截取响应体纯文本摘要，用于日志与异常 message 保真。"""
    try:
        text = response.text or ""
    except Exception:  # noqa: BLE001 - 摘要取不到不影响主流程
        return ""
    text = " ".join(text.split())
    return text[:limit]


def _is_session_dead_rate_limit(response, remaining: int | None) -> bool:
    """判定 429 是否为会话失效掉进匿名桶：配额已尽，或响应体明确是限流文本。

    有效账号有独立配额；token 失效后请求归入匿名共享桶，平台同样返 429，
    但此时普通退避无效，应先重建会话再重试。
    """
    if response.status_code != 429:
        return False
    if remaining is not None:
        # 余量头可读：配额耗尽才判会话失效；仍有余量的是账号桶普通限流，不重建。
        return remaining <= 0
    return "rate limit" in _body_excerpt(response).lower()


def get_json(session, url, *, log=None, refresh_session=None, **kwargs):
    active_session = session
    last_attempt = _MAX_RETRIES - 1
    refresh_attempt = 0
    rate_limited = False
    reason = "请求未发出"

    def _do_refresh() -> requests.Session | None:
        nonlocal active_session, reason
        if refresh_session is None:
            return None
        try:
            new_session = refresh_session()
        except Exception as exc:  # noqa: BLE001 - 刷新失败落到退避/快速失败
            reason += f"，session 刷新失败: {exc}"
            return None
        if new_session is None:
            reason += "，session 刷新未返回有效会话"
            return None
        active_session = new_session
        return new_session

    attempt = 0
    prepare_retries = 0
    while attempt < _MAX_RETRIES:
        wait = min(2 ** attempt, _RETRY_CAP_SECONDS)
        try:
            response = active_session.get(url, timeout=_REQUEST_TIMEOUT, **kwargs)
        except (requests.Timeout, requests.ConnectionError) as exc:
            reason = type(exc).__name__
        else:
            reason = f"HTTP {response.status_code}"
            excerpt = _body_excerpt(response)
            if excerpt:
                reason += f"，body: {excerpt}"
            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError:
                    # BRAIN 可能在数据准备期间返回 HTTP 200 和空响应体。
                    reason += "，响应为空或不是有效 JSON"
                    # 数据准备期单独退避：不占普通重试次数，给新 alpha 的 PnL 首算留时间。
                    if prepare_retries < _PREPARE_MAX_RETRIES:
                        prepare_retries += 1
                        try:
                            retry_after = float(response.headers.get("Retry-After", "0"))
                        except ValueError:
                            retry_after = 0
                        if math.isfinite(retry_after) and retry_after > 0:
                            # 平台对 200+空 body 常回 Retry-After: 1，对 PnL 首算远远不够；
                            # 取「平台值」与「准备期阶梯」的较大者，封顶 _RETRY_CAP_SECONDS。
                            prepare_wait = min(max(retry_after,
                                                   _PREPARE_WAIT_SECONDS * prepare_retries),
                                               _RETRY_CAP_SECONDS)
                        else:
                            prepare_wait = min(_PREPARE_WAIT_SECONDS * prepare_retries,
                                               _PREPARE_WAIT_CAP)
                        if log is not None:
                            log(f"{url} 数据准备中（HTTP 200 空 body），"
                                f"{prepare_wait:g} 秒后重试 "
                                f"({prepare_retries}/{_PREPARE_MAX_RETRIES})")
                        time.sleep(prepare_wait)
                        continue
            elif response.status_code == 401 and refresh_session is not None:
                # 401 刷新独立计数，最多刷新 3 次，不随普通重试次数放大。
                if refresh_attempt < 3 and _do_refresh() is not None:
                    refresh_attempt += 1
                    if log is not None:
                        log(f"{url} 返回 HTTP 401，刷新 BRAIN session 后重试 ({refresh_attempt}/3)")
                    attempt += 1
                    continue
                response.raise_for_status()
            elif response.status_code not in (202, 204, 408, 429, 500, 502, 503, 504):
                response.raise_for_status()

            if response.status_code == 429:
                rate_limited = True
                remaining = _remaining_quota(response.headers)
                if remaining is not None:
                    reason += f"，remaining={remaining}"
                # 会话失效类限流（token 过期掉进匿名共享桶）：普通退避无效，
                # 先重建会话再重试，与 401 走同一条刷新路径。
                if (
                    refresh_session is not None
                    and refresh_attempt < 3
                    and _is_session_dead_rate_limit(response, remaining)
                    and _do_refresh() is not None
                ):
                    refresh_attempt += 1
                    if log is not None:
                        log(f"{url} 返回 HTTP 429（疑似会话失效），刷新 BRAIN session 后重试 ({refresh_attempt}/3)")
                    attempt += 1
                    continue
                # 小时配额已尽：继续重试只会白白烧额度，直接快速失败交由上层退避。
                if remaining is not None and remaining <= 0:
                    break

            try:
                retry_after = float(response.headers.get("Retry-After", "0"))
            except ValueError:
                retry_after = 0
            if math.isfinite(retry_after):
                wait = min(max(wait, retry_after), _RETRY_CAP_SECONDS)
        if attempt < last_attempt:
            if log is not None:
                log(f"{url} 返回 {reason}，{wait:g} 秒后重试 ({attempt + 1}/{last_attempt})")
            time.sleep(wait)
        attempt += 1
    message = f"{url} 重试后仍不可用：{reason}"
    if rate_limited:
        raise UpstreamRateLimited(message)
    raise UpstreamUnavailable(message)


def account_id(session, *, log=None, refresh_session=None) -> str:
    result = get_json(
        session, f"{API}{CONSULTANT_SUMMARY_PATH}", log=log, refresh_session=refresh_session
    )
    account = str((result.get("leaderboard") or {}).get("user") or "").strip()
    if not account:
        raise ValueError("无法识别当前 BRAIN 账号")
    return account


def submitted_alphas(session, cancel_event=None, *, log=None, refresh_session=None):
    alphas = {}
    before = None
    count = 0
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
