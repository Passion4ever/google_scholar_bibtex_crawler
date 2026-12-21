import logging

import httpx

from .classify import classify
from .config import Config
from .matching import consolidate, score_titles
from .models import Result
from .normalize import normalize_bibtex

logger = logging.getLogger(__name__)


def _best_dblp_conference(query, candidates, high):
    """候选里匹配该标题的 DBLP 会议条目(proceedings-article),没有返回 None。

    会议论文以 DBLP 官方 .bib 为权威来源。
    """
    best = None
    for c in candidates:
        if c.source == "dblp" and c.type == "proceedings-article" and c.url:
            s = score_titles(query, c.title)
            if s >= high and (best is None or s > best[0]):
                best = (s, c)
    return best[1] if best else None


async def resolve(query: str, *, client: httpx.AsyncClient, sources, cfg: Config) -> Result:
    """处理一条输入,返回带溯源的 Result。

    sources 需提供:
      - async doi_fetch(client, doi, mailto) -> Optional[str]
      - async dblp_bib(client, url, mailto) -> Optional[str]
      - async search_all(client, title, cfg) -> (list[Candidate], dblp_down: bool)
    """
    kind, val = classify(query)

    if kind == "doi":
        bib = await sources.doi_fetch(client, val, mailto=cfg.mailto)
        if bib:
            return Result(query=query, bibtex=normalize_bibtex(bib), doi=val,
                          source="doi.org", confidence="exact-doi")
        return Result(query=query, confidence="failed",
                      error="DOI content negotiation failed")

    # 标题:并发消歧 + 多源交叉验证
    candidates, dblp_down = await sources.search_all(client, val, cfg)
    decision = consolidate(val, candidates, high=cfg.high, low=cfg.low)

    if decision is not None:
        review = decision.confidence == "review"
        cand = decision.candidate
        src = cand.source
        if decision.agreement >= 2:
            src = f"{src}(+{decision.agreement - 1} 源印证)"
        note = decision.note if review else None

        # ① 会议论文 → 优先取 DBLP 官方 .bib(权威会议引用)
        conf = _best_dblp_conference(val, candidates, cfg.high)
        if conf is not None:
            bib = await sources.dblp_bib(client, conf.url, mailto=cfg.mailto)
            if bib:
                return Result(query=query, bibtex=normalize_bibtex(bib),
                              doi=conf.doi, source="dblp",
                              confidence=decision.confidence,
                              match_title=conf.title, score=decision.score,
                              review=review, error=note)

        # ② 有 DOI → DOI content negotiation 取权威
        if cand.doi:
            bib = await sources.doi_fetch(client, cand.doi, mailto=cfg.mailto)
            if bib:
                return Result(query=query, bibtex=normalize_bibtex(bib),
                              doi=cand.doi, source=src, confidence=decision.confidence,
                              match_title=cand.title, score=decision.score,
                              review=review, error=note)
        # ③ 源有原生 bibtex(如 S2)
        if cand.bibtex:
            return Result(query=query, bibtex=normalize_bibtex(cand.bibtex),
                          doi=cand.doi, source=src, confidence=decision.confidence,
                          match_title=cand.title, score=decision.score,
                          review=review, error=note)

    # 无可接受匹配。若 DBLP 当时不可用 → 标记可重试(可能漏会议版),而非静默失败
    if dblp_down:
        return Result(query=query, confidence="failed",
                      error="DBLP 暂不可用,可能漏会议版,请稍后重试")
    return Result(query=query, confidence="failed",
                  error="no acceptable match across sources")
