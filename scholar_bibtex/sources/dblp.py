import asyncio
import logging
from typing import List, Optional

import httpx

from ..models import Candidate
from ..matching import score_titles, HIGH_DEFAULT
from .base import USER_AGENT, SourceUnavailable

logger = logging.getLogger(__name__)

_TIMEOUT = httpx.Timeout(25.0)
# 主站常对突发请求限流;失败切镜像
_BASES = ["https://dblp.org", "https://dblp.uni-trier.de"]
_PAGE = 100


def _int(val) -> Optional[int]:
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _candidate_type(info: dict) -> Optional[str]:
    """把 DBLP 的类型/venue 映射到统一 type。"""
    t = (info.get("type") or "").lower()
    venue = (info.get("venue") or "").lower()
    if venue == "corr" or "informal" in t:
        return "posted-content"          # CoRR = arXiv 预印本
    if "conference" in t or "workshop" in t:
        return "proceedings-article"
    if "journal" in t:
        return "journal-article"
    return None


def _to_candidates(hits: list) -> List[Candidate]:
    out: List[Candidate] = []
    for h in hits:
        info = h.get("info", {})
        title_val = info.get("title")
        if not title_val:
            continue
        out.append(Candidate(
            title=title_val.rstrip("."),
            doi=info.get("doi"),
            source="dblp",
            year=_int(info.get("year")),
            type=_candidate_type(info),
            url=info.get("url"),
            venue=info.get("venue"),
        ))
    return out


def _best_score(title: str, hits: list) -> float:
    return max((score_titles(title, h.get("info", {}).get("title", "").rstrip("."))
                for h in hits), default=0.0)


async def _page(client, base, title, offset, mailto) -> dict:
    headers = {"User-Agent": USER_AGENT(mailto)}
    resp = await client.get(f"{base}/search/publ/api",
                            params={"q": title, "format": "json", "h": _PAGE, "f": offset},
                            headers=headers, timeout=_TIMEOUT)
    resp.raise_for_status()
    return resp.json()["result"]["hits"]


async def search(client: httpx.AsyncClient, title: str, mailto: Optional[str] = None,
                 high: float = HIGH_DEFAULT, cap: int = 300) -> List[Candidate]:
    """DBLP 检索(对 DBLP 礼貌):先查第一页;只有第一页没满分匹配且还有更多结果时才翻页。

    DBLP 对光标题的相关性排序会把原作埋掉,但它在结果集里——翻页拿全后用我们的
    相似度挑出真论文。首选主站,失败切镜像。两站都失败返回 []。
    """
    hits = None
    base_used = None
    total = 0
    for base in _BASES:
        try:
            data = await _page(client, base, title, 0, mailto)
            total = int(data.get("@total", "0"))
            hits = data.get("hit", [])
            base_used = base
            break
        except (httpx.HTTPError, ValueError, KeyError) as e:
            logger.debug("DBLP %s 失败: %s", base, e)
            continue
    if hits is None:
        raise DblpUnavailable(title)   # 让上层"优雅降级",而不是静默当作无结果

    # 第一页已有满分(具体标题的常见情况)→ 不翻页,省请求
    if _best_score(title, hits) < high and total > len(hits):
        for offset in range(len(hits), min(total, cap), _PAGE):
            await asyncio.sleep(1.0)   # 翻页之间留间隔,别惹限流
            try:
                hits += (await _page(client, base_used, title, offset, mailto)).get("hit", [])
            except (httpx.HTTPError, ValueError, KeyError):
                break

    return _to_candidates(hits)


async def fetch_bib(client: httpx.AsyncClient, rec_url: str,
                    mailto: Optional[str] = None) -> Optional[str]:
    """按 DBLP 记录 URL 取官方 .bib(会议论文的权威来源)。失败切镜像。"""
    headers = {"User-Agent": USER_AGENT(mailto)}
    urls = [rec_url, rec_url.replace("dblp.org", "dblp.uni-trier.de")]
    for u in urls:
        try:
            resp = await client.get(u.rstrip("/") + ".bib", headers=headers,
                                    timeout=_TIMEOUT, follow_redirects=True)
            if resp.status_code == 200 and "@" in resp.text:
                return resp.text.strip()
        except httpx.HTTPError as e:
            logger.debug("DBLP .bib 取回失败 %s: %s", u, e)
    return None


class DblpUnavailable(SourceUnavailable):
    """DBLP 两站都连不上(限流/宕机)。上层据此标记"会议待重试"而非拿错。"""
