import logging
from typing import List, Optional

import httpx

from ..models import Candidate
from .base import USER_AGENT, get_with_retry

logger = logging.getLogger(__name__)

_TIMEOUT = httpx.Timeout(20.0)


def _year(item: dict) -> Optional[int]:
    try:
        return item["issued"]["date-parts"][0][0]
    except (KeyError, IndexError, TypeError):
        return None


async def search(
    client: httpx.AsyncClient, title: str, mailto: Optional[str] = None, rows: int = 15
) -> List[Candidate]:
    params = {"query.bibliographic": title, "rows": rows}
    if mailto:
        params["mailto"] = mailto
    headers = {"User-Agent": USER_AGENT(mailto)}
    try:
        resp = await get_with_retry(client, "https://api.crossref.org/works", params=params,
                                    headers=headers, timeout=_TIMEOUT)
        resp.raise_for_status()
        items = resp.json()["message"]["items"]
    except (httpx.HTTPError, KeyError, ValueError) as e:
        logger.debug("Crossref 检索失败: %s", e)
        return []

    out: List[Candidate] = []
    for it in items:
        titles = it.get("title") or []
        if not titles:
            continue
        out.append(Candidate(
            title=titles[0],
            doi=it.get("DOI"),
            source="crossref",
            year=_year(it),
            type=it.get("type"),
        ))
    return out


async def fetch_meta(client: httpx.AsyncClient, doi: str,
                     mailto: Optional[str] = None) -> dict:
    """从 Crossref JSON 取补充元数据;请求失败返回 {}。

    venue:期刊用 container-title,预印本用 institution(如 bioRxiv)
    print_year:见刊年(published-print),没有为 None —— 引用惯例用见刊年而非网络首发年
    article_number:文章号(无页码的期刊用它当页码),没有为 None
    """
    headers = {"User-Agent": USER_AGENT(mailto)}
    params = {"mailto": mailto} if mailto else None
    try:
        resp = await get_with_retry(client, f"https://api.crossref.org/works/{doi}",
                                    params=params, headers=headers, timeout=_TIMEOUT)
        resp.raise_for_status()
        msg = resp.json()["message"]
    except (httpx.HTTPError, KeyError, ValueError) as e:
        logger.debug("Crossref 元数据查询失败: %s", e)
        return {}

    venue = None
    ct = msg.get("container-title") or []
    if ct and ct[0]:
        venue = ct[0]
    else:
        inst = msg.get("institution") or []
        if inst and isinstance(inst[0], dict) and inst[0].get("name"):
            venue = inst[0]["name"]

    print_year = None
    try:
        print_year = int(msg["published-print"]["date-parts"][0][0])
    except (KeyError, IndexError, TypeError, ValueError):
        pass

    article_number = msg.get("article-number") or None
    return {"venue": venue, "print_year": print_year,
            "article_number": str(article_number) if article_number else None}


async def fetch_venue(client: httpx.AsyncClient, doi: str,
                      mailto: Optional[str] = None) -> Optional[str]:
    """从 Crossref JSON 取 venue:期刊用 container-title,预印本用 institution(如 bioRxiv)。"""
    return (await fetch_meta(client, doi, mailto=mailto)).get("venue")
