import asyncio
import logging
from typing import Dict, List

from . import crossref, openalex, dblp, openreview, semantic_scholar
from .base import SourceUnavailable
from .doi_negotiation import fetch_bibtex as _doi_fetch
from ..matching import _PREPRINT_DOI, is_preprint, score_titles
from ..normalize import has_venue, inject_journal, set_field
from ..ratelimit import RateLimiter
from ..verify import parse_entry

logger = logging.getLogger(__name__)

_LABELS = {"dblp": "DBLP", "semantic_scholar": "Semantic Scholar",
           "crossref": "Crossref", "openalex": "OpenAlex"}
_HINTS = {
    "dblp": "防机器人验证页;会议论文改查 OpenReview 和谷歌学术",
    "semantic_scholar": "检查 .env 里的 SEMANTIC_SCHOLAR_API_KEY",
}


class DefaultSources:
    """真实源聚合,带每源限流与熔断。供 pipeline.resolve 注入。"""

    TRIP = 3            # 某个源连续这么多次"不可用"后,本次运行不再请求它
    DBLP_TRIP = TRIP

    def __init__(self):
        self.disabled: Dict[str, str] = {}     # 源名 -> 熔断时的原因
        self.notices: List[str] = []           # 给用户看的提示(每个源至多一条)
        self._streak: Dict[str, int] = {}
        # Crossref:响应头写着列表检索 3 次/秒、单条记录 10 次/秒,但实测(2026-12)只要并发
        # 稍高就大面积 429(无 Retry-After),单条记录完全串行则几乎不拒。
        # doi.org 的内容协商也会跳转到 api.crossref.org,所以与单条记录共用一个串行限流器。
        self._limiters = {
            "crossref": RateLimiter(concurrency=2, min_interval=0.35),
            "crossref_single": RateLimiter(concurrency=1, min_interval=0.12),
            "openalex": RateLimiter(concurrency=8),
            # DBLP 对突发限流很狠 → 串行 + 间隔,极度礼貌
            "dblp": RateLimiter(concurrency=1, min_interval=2.0),
            "semantic_scholar": RateLimiter(concurrency=1, min_interval=1.0),
            "openreview": RateLimiter(concurrency=1, min_interval=1.0),
        }

    @property
    def dblp_disabled(self) -> bool:
        return "dblp" in self.disabled

    async def doi_fetch(self, client, doi, mailto=None):
        async with self._limiters["crossref_single"]:
            bib = await _doi_fetch(client, doi, mailto=mailto)
        if not bib:
            return bib
        preprint = bool(_PREPRINT_DOI.match(doi))
        if preprint and has_venue(bib):
            return bib
        async with self._limiters["crossref_single"]:
            meta = await crossref.fetch_meta(client, doi, mailto=mailto)
        # 预印本等缺 journal 的条目:把 Crossref 的 venue 填进 journal(如 bioRxiv)
        if meta.get("venue") and not has_venue(bib):
            bib = inject_journal(bib, meta["venue"])
        if preprint:
            return bib
        entry = parse_entry(bib)
        # 年份用见刊年(doi.org 给的是最早日期,常是网络首发年,与卷号对不上)
        py = meta.get("print_year")
        if py and str(py) not in str(entry.get("year") or ""):
            bib = set_field(bib, "year", str(py))
        # 无页码的期刊:用文章号当页码
        if meta.get("article_number") and not entry.get("pages"):
            bib = set_field(bib, "pages", meta["article_number"], overwrite=False)
        return bib

    async def dblp_bib(self, client, url, mailto=None):
        """取 DBLP 官方 .bib(会议论文权威来源)。"""
        async with self._limiters["dblp"]:
            return await dblp.fetch_bib(client, url, mailto=mailto)

    async def openreview_search(self, client, title, year=None, want=None):
        """OpenReview 上的会议收录记录(ICLR 等)。匿名限流很紧,所以串行。"""
        async with self._limiters["openreview"]:
            return await openreview.search(client, title, year=year, want=want)

    def _record(self, name: str, error) -> None:
        """记一次"不可用";连续 TRIP 次则本次运行停用该源,并留一条提示。"""
        if name in self.disabled:
            return
        self._streak[name] = self._streak.get(name, 0) + 1
        if self._streak[name] >= self.TRIP:
            reason = str(error) if name != "dblp" else ""
            self.disabled[name] = reason
            label = _LABELS.get(name, name)
            detail = "、".join(x for x in (reason, _HINTS.get(name, "")) if x)
            self.notices.append(f"{label} 本次不可用,已自动跳过" + (f"({detail})" if detail else ""))
            logger.debug("%s 连续 %d 次不可用,停用", name, self.TRIP)

    async def search_all(self, client, title, cfg):
        """并发检索多源。返回 (candidates, dblp_down)。

        dblp_down=True 表示 DBLP 连不上,上层据此优雅降级(标记重试),
        避免会议论文因 DBLP 缺席而被 Crossref 错配。
        """
        async def run(name, coro_factory):
            # 已熔断的源:排队中的请求直接放弃,不再各等一遍间隔
            limiter = self._limiters[name]
            if not await limiter.enter_unless(lambda: name in self.disabled):
                raise SourceUnavailable(name)
            try:
                return await coro_factory()
            finally:
                await limiter.__aexit__(None, None, None)

        coros = {}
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

        merged = []
        dblp_down = False

        async def collect(named: dict):
            nonlocal dblp_down
            names = list(named)
            results = await asyncio.gather(*named.values(), return_exceptions=True)
            for name, r in zip(names, results):
                if isinstance(r, Exception):
                    if isinstance(r, SourceUnavailable):
                        self._record(name, r)
                        if name == "dblp":
                            dblp_down = True
                    else:
                        logger.debug("%s 检索异常: %s", name, r)
                    continue
                self._streak[name] = 0
                merged.extend(r)

        await collect(coros)

        # Crossref 的标题检索每次约 3 秒、又对并发敏感,是整批最慢的一环。
        # 其它源已给出"标题达标、带 DOI、非预印本"的结果时就不再问它;
        # 没找到、分数不够或只有预印本(可能另有正式版)时才问。
        settled = any(c.doi and not is_preprint(c) and score_titles(title, c.title) >= cfg.high
                      for c in merged)
        if not settled:
            await collect({"crossref": run(
                "crossref", lambda: crossref.search(client, title, mailto=cfg.mailto))})
        return merged, dblp_down
