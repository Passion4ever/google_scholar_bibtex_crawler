"""统一流水线的编排层:先 API、按输入核对,不过关的再上谷歌学术。

它站在两套东西之上,互不耦合:
  - 纯 API 的 `pipeline.resolve`(快,但会拿到预印本/同名别篇)
  - 浏览器抓取器(慢、要过验证码,但覆盖面广)
每条结果都用 `verify` 对着输入行核对,最终只有三种结局:
  采纳(全部核对通过)/ 存疑(多半是同一篇,但有一项对不上)/ 失败(没找到同一篇)。
"""
import asyncio
import time
import logging
import os
import re
from dataclasses import dataclass, field
from typing import List, Optional

import httpx

from .normalize import normalize_bibtex
from .pipeline import resolve
from .progress import Block, format_block, format_entry, load_blocks, write_atomic
from .models import Result
from .refparse import Ref, parse_ref
from .report import Row, build_report
from .sources.openreview import usable_bibtex
from .verify import Check, line_has_pages, parse_entry, same_venue, verify

logger = logging.getLogger(__name__)

_STAGE_RANK = {"api": 0, "scholar": 1, "legacy": 2}
SAVE_EVERY = 2.0            # API 阶段每隔这么多秒落一次盘
BROWSER_ERROR_LIMIT = 3     # 浏览器连续出错这么多次就停止该阶段(多半是窗口被关了)


@dataclass
class GsError:
    """浏览器抓取抛异常时的替身结果(与 scholar_browser.GsOutcome 同形)。"""
    error: str
    aborted: bool = False
    bibtex: Optional[str] = None


# 会议论文在 API 阶段常常只有预印本(没有 DOI,DBLP 又访问不了)。OpenReview 有 ICLR 等会议的
# 官方记录,还镜像了一部分 DBLP 记录,所以行里引的是会议时先问它,能省掉开浏览器、过验证码。
# 它的记录有时没有页码:行里写了页码而记录没有时,先留作备用,去谷歌学术找更全的。
_CONFERENCE = re.compile(
    r"conference|proceedings|workshop|symposium|advances in neural|"
    r"\b(?:ICLR|ICML|NeurIPS|NIPS|CVPR|ICCV|ECCV|AAAI|IJCAI|ACL|EMNLP|NAACL|KDD|UAI|AISTATS)\b",
    re.IGNORECASE)

_JOURNAL_PROCEEDINGS = re.compile(
    r"proceedings of the (?:national academy|royal society)[^,.;]*|"
    r"proc\w*\.? natl\w*\.? acad\w*\.? sci\w*|proceedings of the ieee(?=\s*[,.;\d]|\s*$)",
    re.IGNORECASE)
_API_MISS = "API 各来源都没有找到(这篇可能没有 DOI;会议论文库 DBLP 目前访问不了)"
_WAITING = "等待谷歌学术阶段(重跑同一命令可继续)"


@dataclass
class _Cand:
    """一条候选 BibTeX 及其核对结果。"""
    stage: str          # api | scholar | legacy
    bibtex: str
    source: str
    check: Check


@dataclass
class _Item:
    ref: Ref
    block: Optional[Block] = None       # 原样保留的旧块(已定过结果)
    result: Optional[Result] = None     # 本次定下的最终结果
    pool: List[_Cand] = field(default_factory=list)
    reason: str = ""                    # 最近一次没拿到结果的原因
    browser_ok: bool = True             # 纯 DOI 输入失败后不进浏览器阶段
    kept: bool = False                  # 旧结果直接沿用(不计入本次待处理)
    legacy: Optional[Block] = None      # 没通过重新核对的旧块;本条没做完时原样留着,不丢用户已有的东西
    unfinished: bool = False            # 浏览器阶段中断,本条没轮到
    asked_openreview: bool = False
    fallback: Optional[_Cand] = None    # 核对通过但字段不全的备用结果(谷歌学术没有更好的就用它)

    @property
    def done(self) -> bool:
        return self.block is not None or self.result is not None


def _read_inputs(path: str) -> List[str]:
    """读输入:去空行和 # 注释,按原始行去重并保持顺序。"""
    seen, out = set(), []
    with open(path, "r", encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if not ln or ln.startswith("#") or ln in seen:
                continue
            seen.add(ln)
            out.append(ln)
    return out


def _to_result(ref: Ref, cand: _Cand, review: bool) -> Result:
    # 标题写法取输入行(仅当确认是同一标题时);其余事实都来自来源
    override = ref.title if (cand.check.title_exact and ref.title) else None
    entry = parse_entry(cand.bibtex)
    return Result(
        query=ref.raw,
        bibtex=normalize_bibtex(cand.bibtex, title_override=override),
        source=cand.source,
        confidence="review" if review else "high",
        match_title=entry.get("title"),
        score=cand.check.title_score,
        review=review,
        error="; ".join(cand.check.problems) if review else None,
        checked=cand.check.summary(),
        notes=list(cand.check.notes),
        stage=cand.stage,
    )


def _best_review(pool: List[_Cand], low: float) -> Optional[_Cand]:
    """候选池里最值得作为"存疑"输出的一条;没有标题够像的返回 None。"""
    eligible = [c for c in pool if c.check.title_score >= low]
    if not eligible:
        return None
    return min(eligible, key=lambda c: (len(c.check.problems), c.check.is_preprint,
                                        _STAGE_RANK.get(c.stage, 9)))


def _render(items: List[_Item], orphans: List[Block] = ()) -> str:
    parts = []
    for it in items:
        if it.block is not None:
            parts.append(format_block(it.block))
        elif it.result is not None and not (it.unfinished and it.legacy is not None):
            parts.append(format_entry(it.result))
        elif it.legacy is not None:
            parts.append(format_block(it.legacy))
        else:
            parts.append(format_entry(Result(query=it.ref.raw, confidence="failed",
                                             error=_WAITING)))
    parts.extend(format_block(b) for b in orphans)
    return "".join(parts)


def _report_row(index: int, it: _Item, high: float) -> Row:
    """一条输入在核对清单里的样子。出入是拿(输入行, 最终 BibTeX)当场重新对照出来的,
    所以沿用的旧条目也有。"""
    ref = it.ref
    bibtex, review, reasons = None, False, []
    if it.block is not None or (it.unfinished and it.legacy is not None):
        block = it.block if it.block is not None else it.legacy
        bibtex = block.bibtex
        for c in block.comments:
            if c.startswith("% REVIEW"):
                review = True
                reasons = [x.strip() for x in c[len("% REVIEW"):].lstrip(": ").split(" | Source")[0]
                           .split(";") if x.strip()]
        if it.block is None:        # 没做完、暂留旧条目
            return Row(index, ref.raw, "failed", details=[
                (it.result.error if it.result else "") or "未处理完",
                ".bib 里暂时保留着这条的旧条目(没通过重新核对,也没有 % REVIEW 标记)"])
    elif it.result is not None and it.result.ok:
        bibtex, review = it.result.bibtex, it.result.review
        reasons = [x.strip() for x in (it.result.error or "").split(";") if x.strip()]
    else:
        why = (it.result.error if it.result else "") or _WAITING
        return Row(index, ref.raw, "failed", details=[why])

    key = str(parse_entry(bibtex).get("ID") or "")
    if not ref.title:               # 纯 DOI 输入:没有可对照的内容
        return Row(index, ref.raw, "ok", key=key, unchecked="按 DOI 取回,行里没有可对照的信息")
    check = verify(ref, bibtex, high)
    skipped = [name for name, value in (("作者", check.author), ("年份", check.year))
               if value is None]
    unchecked = f"未能核对: {'、'.join(skipped)}(行里没有这项信息)" if skipped else ""
    if not ref.has_context and check.author is None:
        unchecked = "行里只有标题:作者、年份、卷期页都无从对照"
    if review:
        return Row(index, ref.raw, "review", key=key, details=reasons + check.notes)
    if not check.accepted:
        # 没有 % REVIEW 标记、但按现在的规则核对不过(手改过的条目、旧版本留下的条目)
        return Row(index, ref.raw, "review", key=key, details=check.problems + check.notes + [
            "这条是沿用的已有条目,.bib 里没有 % REVIEW 标记;确认不对的话删掉它重跑"])
    status = "notes" if check.notes else "ok"
    return Row(index, ref.raw, status, key=key, details=list(check.notes), unchecked=unchecked)


async def _default_fetcher_factory():
    from .scholar_browser import ScholarFetcher     # 只在真要开浏览器时才导入
    fetcher = ScholarFetcher()
    await fetcher.start()
    return fetcher


async def run(input_file: str, output_file: str, *, cfg, sources, mode: str = "auto",
              fetcher_factory=None, on_progress=None, on_stage=None) -> dict:
    """处理一个输入文件。mode: auto(先 API 再谷歌学术)| api(不开浏览器)| browser(只用谷歌学术)。"""
    if mode not in ("auto", "api", "browser"):
        raise ValueError(f"未知 mode: {mode}")
    fetcher_factory = fetcher_factory or _default_fetcher_factory

    def stage(text: str):
        if on_stage:
            on_stage(text)

    # ---- 读输入与旧输出 ----
    blocks = load_blocks(output_file)
    items: List[_Item] = []
    for raw in _read_inputs(input_file):
        it = _Item(ref=parse_ref(raw))
        old = blocks.get(raw)
        if old is not None and old.bibtex:
            if old.is_checked or it.ref.doi:
                it.block, it.kept = old, True
            else:
                # 旧版本留下的条目:离线对着输入行重新核对一遍
                cand = _Cand("legacy", old.bibtex, "旧结果", verify(it.ref, old.bibtex, cfg.high))
                if cand.check.accepted:
                    it.result, it.kept = _to_result(it.ref, cand, review=False), True
                else:
                    it.legacy = old
                    if cand.check.title_score >= cfg.low:
                        it.pool.append(cand)
        items.append(it)

    # 输出文件里有、本次输入里没有的旧条目(换了输入文件、删改了某行):原样留在末尾,不清掉
    wanted = {it.ref.raw for it in items}
    orphans = [b for q, b in blocks.items() if q not in wanted and b.bibtex]

    todo = [it for it in items if not it.done]
    total = len(todo)
    counter = {"n": 0}
    stats = {"accepted_api": 0, "accepted_scholar": 0, "review": [], "failed": []}

    last_save = {"t": time.monotonic()}

    def save():
        write_atomic(output_file, _render(items, orphans))
        last_save["t"] = time.monotonic()

    def finalize(it: _Item, result: Result):
        it.result = result
        if not result.ok:
            stats["failed"].append(it.ref.raw)
        elif result.review:
            stats["review"].append(it.ref.raw)
        elif result.stage == "scholar":
            stats["accepted_scholar"] += 1
        else:
            stats["accepted_api"] += 1
        counter["n"] += 1
        if on_progress:
            on_progress(counter["n"], total, result)
        if time.monotonic() - last_save["t"] >= SAVE_EVERY:
            save()          # 边做边存:被强行终止时最多丢最近几秒的成果

    def fail(it: _Item, reason: str):
        finalize(it, Result(query=it.ref.raw, confidence="failed", error=reason))

    def finalize_from_pool(it: _Item):
        if it.fallback is not None:         # 核对通过、只是字段不全:好过存疑或失败
            finalize(it, _to_result(it.ref, it.fallback, review=False))
            return
        best = _best_review(it.pool, cfg.low)
        if best is not None:
            finalize(it, _to_result(it.ref, best, review=True))
        else:
            fail(it, it.reason or "各来源都没有找到对得上的结果")

    async def openreview_one(it: _Item) -> bool:
        """去 OpenReview 找这条的正式发表版;找到且核对通过就定下来。"""
        search = getattr(sources, "openreview_search", None)
        ref = it.ref
        if (search is None or not getattr(cfg, "use_openreview", True) or it.done
                or it.asked_openreview or not ref.title or not ref.has_context
                or ref.cites_preprint):
            return False
        it.asked_openreview = True

        def judge(hit) -> Optional[_Cand]:
            bib = usable_bibtex(hit)
            if not bib:
                return None
            check = verify(ref, bib, cfg.high)
            # 必须是行里引的那个会议、那一届:同名论文常有研讨会版本和往届的投稿
            same_year = check.year_exact is not False or any(
                str(y) in (hit.venue or "") for y in ref.years)
            if not (check.accepted and same_year
                    and same_venue(ref, parse_entry(bib), hints=(hit.venue,))):
                return None
            return _Cand("api", bib, "openreview", check)

        try:
            async with httpx.AsyncClient() as orc:
                hits = await search(orc, ref.title, max(ref.years) if ref.years else None,
                                    want=lambda h: judge(h) is not None)
        except Exception as e:
            logger.debug("OpenReview 异常 %s: %s", ref.raw[:40], e)
            return False
        good = [(h, c) for h, c in ((h, judge(h)) for h in hits) if c is not None]
        if not good:
            return False
        # 带页码的优先,其次会议自己的记录优先于 DBLP 镜像
        good.sort(key=lambda hc: (not parse_entry(hc[1].bibtex).get("pages"), not hc[0].official))
        best = good[0][1]
        if line_has_pages(ref) and not parse_entry(best.bibtex).get("pages"):
            it.fallback = best
            return False
        finalize(it, _to_result(ref, best, review=False))
        return True

    def cites_conference(it: _Item) -> bool:
        return bool(_CONFERENCE.search(_JOURNAL_PROCEEDINGS.sub(" ", it.ref.context)))

    def write_report(partial: bool):
        """核对清单。中断时也写:旁边不留一份和 .bib 对不上的旧清单。"""
        rows = [_report_row(index, it, cfg.high) for index, it in enumerate(items, 1)]
        with open(report_path, "w", encoding="utf-8") as f:
            f.write(build_report(rows, input_file, output_file, partial=partial))
        return rows

    report_path = output_file + ".report.txt"
    finished = False
    try:
        # ---- 第一阶段:API ----
        async with httpx.AsyncClient() as client:
            sem = asyncio.Semaphore(cfg.concurrency)

            async def api_one(it: _Item):
                ref = it.ref
                async with sem:
                    try:
                        if ref.doi:
                            r = await resolve(ref.doi, client=client, sources=sources, cfg=cfg)
                            if r.ok:
                                check = verify(ref, r.bibtex, cfg.high)
                                if ref.title and not check.title:
                                    found = str(parse_entry(r.bibtex).get("title") or "")[:80]
                                    finalize(it, Result(
                                        query=ref.raw, doi=ref.doi, source="doi.org",
                                        bibtex=normalize_bibtex(r.bibtex), confidence="review",
                                        review=True, checked=check.summary(), stage="api",
                                        error=f"DOI 指向的论文标题与输入对不上(来源标题: {found})"))
                                    return
                                override = ref.title if (ref.title and check.title_exact) else None
                                finalize(it, Result(
                                    query=ref.raw, doi=ref.doi, source="doi.org",
                                    bibtex=normalize_bibtex(r.bibtex, title_override=override),
                                    confidence="exact-doi", checked="doi✓", stage="api"))
                                return
                            if not ref.title:
                                it.browser_ok = False
                                fail(it, r.error or "DOI 取回失败")
                                return
                        if mode == "browser":
                            return
                        r = await resolve(ref.title, client=client, sources=sources, cfg=cfg)
                    except Exception as e:       # 单条出错不拖垮整批
                        logger.debug("API 阶段异常 %s: %s", ref.raw[:40], e)
                        it.reason = f"API 阶段出错: {e}"
                        return
                if not r.ok:
                    # pipeline 在 DBLP 连不上时会建议"稍后重试";这里后面还有 OpenReview 和谷歌学术,换个说法
                    it.reason = (_API_MISS if "DBLP" in (r.error or "") else r.error) or it.reason
                    return
                cand = _Cand("api", r.bibtex, r.source, verify(ref, r.bibtex, cfg.high))
                # API 自己拿不准(同标题多个 DOI)时,若输入行的作者和年份都核对上了,歧义就消除了
                settled = cand.check.author is True and cand.check.year_exact is True
                if cand.check.accepted and (r.confidence == "high" or settled):
                    finalize(it, _to_result(ref, cand, review=False))
                    return
                if r.review and r.error:         # 多源冲突说明
                    cand.check.problems.append(r.error)
                it.pool.append(cand)

            run_api = [it for it in todo if mode != "browser" or it.ref.doi]
            if run_api:
                stage(f"⏳ 第一阶段: API 检索并核对 {len(run_api)} 条…")
                try:
                    await asyncio.gather(*[api_one(it) for it in run_api])
                finally:
                    save()      # Ctrl-C 也先把已完成的写下来

        pending = [it for it in todo if not it.done]
        ask_first = [it for it in pending if cites_conference(it)]
        if ask_first and getattr(sources, "openreview_search", None) and getattr(cfg, "use_openreview", True):
            stage(f"📄 OpenReview: 查 {len(ask_first)} 条会议论文的正式版(对方限流较紧,可能要等一两分钟)…")
            for it in ask_first:
                await openreview_one(it)
                save()
        pending = [it for it in pending if not it.done]
        if mode == "api":
            for it in pending:
                finalize_from_pool(it)
            pending = []
        save()      # 第一阶段的成果先落盘;未定的暂记为失败,中断后重跑会接着做

        # ---- 第二阶段:谷歌学术 ----
        interrupted = ""
        if pending:
            stage(f"🌐 第二阶段: {len(pending)} 条需要上谷歌学术(会打开浏览器窗口,可能要你手动过验证码)…")
            fetcher = None
            try:
                fetcher = await fetcher_factory()
            except Exception as e:
                stage(f"⚠️ 浏览器阶段不可用: {e} —— 剩余条目按 --no-browser 收尾")
            if fetcher is not None:
                try:
                    errors_in_a_row = 0
                    for it in pending:
                        try:
                            out = await fetcher.fetch(it.ref, cfg.high)
                            errors_in_a_row = 0
                        except Exception as e:      # 单条出错不拖垮整批(Ctrl-C 不在此列)
                            logger.debug("谷歌学术阶段异常 %s: %s", it.ref.raw[:40], e)
                            errors_in_a_row += 1
                            out = GsError(f"浏览器出错: {e}", aborted=errors_in_a_row >= BROWSER_ERROR_LIMIT)
                        if out.aborted:
                            interrupted = out.error or "浏览器阶段中断"
                            stage(f"⚠️ {interrupted} —— 停止谷歌学术阶段,剩余条目保持失败,重跑可继续")
                            break
                        if out.bibtex:
                            cand = _Cand("scholar", out.bibtex, "scholar",
                                         verify(it.ref, out.bibtex, cfg.high))
                            if cand.check.accepted:
                                finalize(it, _to_result(it.ref, cand, review=False))
                            else:
                                it.pool.append(cand)
                        else:
                            it.reason = out.error or it.reason
                        if not it.done and cites_conference(it):
                            await openreview_one(it)        # 谷歌学术也只有预印本 → 问 OpenReview
                        if not it.done:
                            finalize_from_pool(it)
                        save()
                finally:
                    await fetcher.close()

        for it in todo:
            if it.done:
                continue
            if cites_conference(it) and await openreview_one(it):   # 不依赖浏览器,中断了也能查
                continue
            if it.fallback is not None:         # 已有核对通过的备用结果:浏览器中断也照用
                finalize_from_pool(it)
                continue
            if interrupted:
                it.unfinished = True
                fail(it, f"{interrupted}(重跑同一命令可继续)")
            else:
                finalize_from_pool(it)
        save()
        finished = True
    finally:
        rows = write_report(partial=not finished)

    # ---- 失败清单 ----
    failed_path = output_file + ".failed.txt"
    if stats["failed"]:
        with open(failed_path, "w", encoding="utf-8") as f:
            f.write("\n".join(stats["failed"]) + "\n")
    elif os.path.exists(failed_path):
        os.remove(failed_path)

    with_notes = [it.ref.raw for it, row in zip(items, rows) if row.status == "notes"]

    kept = sum(1 for it in items if it.kept)
    stats.update({
        "kept": kept, "skipped": kept, "orphans": len(orphans),
        "report": report_path, "with_notes": with_notes,
        # 整个输出文件的现状(含沿用的旧条目),与核对清单一致
        "totals": {k: sum(1 for r in rows if r.status == k)
                   for k in ("ok", "notes", "review", "failed")},
        "success": stats["accepted_api"] + stats["accepted_scholar"] + len(stats["review"]),
        "dblp_disabled": bool(getattr(sources, "dblp_disabled", False)),
        "notices": list(getattr(sources, "notices", [])),
    })
    return stats
