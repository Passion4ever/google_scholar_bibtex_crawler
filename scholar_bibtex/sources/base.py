import asyncio
from typing import Optional

import httpx

from .. import __version__
from ..ratelimit import TransientError


def USER_AGENT(mailto: Optional[str]) -> str:
    base = f"scholar_bibtex/{__version__}"
    if mailto:
        return f"{base} (mailto:{mailto})"
    return base


def classify_http_error(status: int) -> None:
    """429 / 5xx 抛 TransientError(可重试);其余返回 None。"""
    if status == 429 or 500 <= status < 600:
        raise TransientError(f"HTTP {status}")
    return None


class SourceUnavailable(Exception):
    """某个数据源当前不可用(被限流、鉴权失败、被防机器人页面挡住)。

    聚合层据此计数,连续多次后本次运行不再请求该源。
    """


RETRY_BASE = 1.0        # 重试退避的基数(秒):1、2、4…
RETRY_MAX_WAIT = 15.0   # 单次等待上限(服务器给的 Retry-After 过大时截断)


async def get_with_retry(client: httpx.AsyncClient, url: str, *, retries: int = 3,
                         **kwargs) -> httpx.Response:
    """GET;遇到 429 / 5xx / 网络超时按退避重试。重试用尽时返回最后一次响应(或抛出最后的异常)。"""
    for attempt in range(retries):
        last = attempt == retries - 1
        try:
            resp = await client.get(url, **kwargs)
        except (httpx.TimeoutException, httpx.TransportError):
            if last:
                raise
            await asyncio.sleep(RETRY_BASE * (2 ** attempt))
            continue
        if resp.status_code == 429 or 500 <= resp.status_code < 600:
            if last:
                return resp
            wait = RETRY_BASE * (2 ** attempt)
            try:
                wait = max(wait, float(resp.headers.get("retry-after", "")))
            except ValueError:
                pass
            await asyncio.sleep(min(wait, RETRY_MAX_WAIT) if RETRY_BASE else 0)
            continue
        return resp
    raise RuntimeError("unreachable")
