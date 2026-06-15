import asyncio
import logging

from . import crossref, openalex, dblp, semantic_scholar
from .doi_negotiation import fetch_bibtex as _doi_fetch
from ..normalize import has_venue, inject_journal
from ..ratelimit import RateLimiter

logger = logging.getLogger(__name__)


class DefaultSources:
    """真实源聚合,带每源限流。供 pipeline.resolve 注入。"""

    def __init__(self):
        self._limiters = {
            "doi": RateLimiter(concurrency=5),
            "crossref": RateLimiter(concurrency=3, min_interval=0.34),
            "openalex": RateLimiter(concurrency=8),
            # DBLP 对突发限流很狠 → 串行 + 间隔,极度礼貌
            "dblp": RateLimiter(concurrency=1, min_interval=2.0),
            "semantic_scholar": RateLimiter(concurrency=1, min_interval=1.0),
        }

    async def doi_fetch(self, client, doi, mailto=None):
        async with self._limiters["doi"]:
            bib = await _doi_fetch(client, doi, mailto=mailto)
        # 预印本等缺 journal 的条目:补查 Crossref venue 填进 journal(如 bioRxiv)
        if bib and not has_venue(bib):
            async with self._limiters["crossref"]:
                venue = await crossref.fetch_venue(client, doi, mailto=mailto)
            if venue:
                bib = inject_journal(bib, venue)
        return bib

    async def dblp_bib(self, client, url, mailto=None):
        """取 DBLP 官方 .bib(会议论文权威来源)。"""
        async with self._limiters["dblp"]:
            return await dblp.fetch_bib(client, url, mailto=mailto)

    async def search_all(self, client, title, cfg):
        """并发检索多源。返回 (candidates, dblp_down)。

        dblp_down=True 表示 DBLP 两站都连不上,上层据此优雅降级(标记重试),
        避免会议论文因 DBLP 缺席而被 Crossref 错配。
        """
        async def run(name, coro_factory):
            async with self._limiters[name]:
                return await coro_factory()

        coros = {"crossref": run("crossref",
                                 lambda: crossref.search(client, title, mailto=cfg.mailto))}
        if cfg.use_openalex:
            coros["openalex"] = run("openalex",
                                    lambda: openalex.search(client, title,
                                                            api_key=cfg.openalex_key,
                                                            mailto=cfg.mailto))
        if cfg.use_dblp:
            coros["dblp"] = run("dblp",
                                lambda: dblp.search(client, title, high=cfg.high,
                                                    mailto=cfg.mailto))
        if cfg.use_semantic_scholar:
            coros["semantic_scholar"] = run("semantic_scholar",
                                            lambda: semantic_scholar.search(
                                                client, title,
                                                api_key=cfg.semantic_scholar_key,
                                                mailto=cfg.mailto))

        names = list(coros)
        results = await asyncio.gather(*coros.values(), return_exceptions=True)
        merged = []
        dblp_down = False
        for name, r in zip(names, results):
            if isinstance(r, Exception):
                if isinstance(r, dblp.DblpUnavailable):
                    dblp_down = True
                    logger.warning("DBLP 暂不可用: %s", title[:50])
                else:
                    logger.debug("%s 检索异常: %s", name, r)
                continue
            merged.extend(r)
        return merged, dblp_down
