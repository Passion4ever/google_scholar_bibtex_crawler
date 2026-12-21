"""OpenReview:ICLR 等会议的官方收录记录(含 BibTeX)。

DBLP 被防机器人页面挡住之后,ICLR 这类没有 DOI、只在 arXiv 和 OpenReview 上的会议论文,
API 只能找到预印本。OpenReview 的检索接口不需要登录,记录里自带官方 BibTeX:
录用的是 @inproceedings,被拒/撤稿/在审的是 @misc 或写着 "Submitted to"。
它还镜像了一部分 DBLP 记录(会议名是缩写,如 "ICLR (Poster)")。

匿名访问限流很紧(两个接口合计约每分钟 5–20 次),所以只对少数条目使用,遇到 429 就等到窗口重置。
"""
import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Callable, List, Optional

import httpx

from ..normalize import normalize_bibtex, set_field
from ..verify import parse_entry

logger = logging.getLogger(__name__)

V1 = "https://api.openreview.net/notes/search"      # 2022 年及以前的会议
V2 = "https://api2.openreview.net/notes/search"     # 2023 年起的会议,以及 DBLP 镜像记录
MAX_WAIT = 65.0                                      # 等限流窗口重置的上限(秒)
_TIMEOUT = 30.0
# 不带邮箱:这里不像 Crossref 有"礼貌池"的约定
_HEADERS = {"User-Agent": "scholar-bibtex (bibliography tool)"}

_NOT_ACCEPTED = re.compile(r"submitted to|under review|withdrawn|rejected|desk.?reject", re.IGNORECASE)

# DBLP 镜像记录里的会议缩写 → 全称(不带主办方,免得写错年代)
_BOOKTITLES = {
    "ICLR": "International Conference on Learning Representations",
    "ICML": "International Conference on Machine Learning",
    "NEURIPS": "Advances in Neural Information Processing Systems",
    "NIPS": "Advances in Neural Information Processing Systems",
    "CVPR": "Conference on Computer Vision and Pattern Recognition",
    "ICCV": "International Conference on Computer Vision",
    "ECCV": "European Conference on Computer Vision",
    "AAAI": "AAAI Conference on Artificial Intelligence",
    "IJCAI": "International Joint Conference on Artificial Intelligence",
    "ACL": "Annual Meeting of the Association for Computational Linguistics",
    "EMNLP": "Conference on Empirical Methods in Natural Language Processing",
    "NAACL": "Conference of the North American Chapter of the Association for Computational Linguistics",
    "NAACL-HLT": "Conference of the North American Chapter of the Association for Computational Linguistics",
    "KDD": "ACM SIGKDD Conference on Knowledge Discovery and Data Mining",
    "UAI": "Conference on Uncertainty in Artificial Intelligence",
    "AISTATS": "International Conference on Artificial Intelligence and Statistics",
    "COLT": "Conference on Learning Theory",
}


@dataclass
class Hit:
    title: str
    bibtex: str
    venue: Optional[str]    # 如 "ICLR 2021 Spotlight"、"Submitted to ICLR 2023"
    official: bool          # 会议自己的记录(True)还是 DBLP 镜像(False)


def _val(x):
    return x.get("value") if isinstance(x, dict) else x


def _hits(data: dict) -> List[Hit]:
    out = []
    for note in data.get("notes") or []:
        content = note.get("content") or {}
        title, bib = _val(content.get("title")), _val(content.get("_bibtex"))
        if not title or not bib:
            continue
        inv = note.get("invitation") or " ".join(note.get("invitations") or [])
        out.append(Hit(title=str(title), bibtex=str(bib), venue=_val(content.get("venue")),
                       official="dblp" not in str(inv).lower()))
    return out


async def _query(client: httpx.AsyncClient, base: str, title: str) -> List[Hit]:
    params = {"term": title, "type": "terms", "content": "all", "source": "forum", "limit": 10}
    for attempt in range(2):
        try:
            resp = await client.get(base, params=params, headers=_HEADERS, timeout=_TIMEOUT)
            if resp.status_code == 429 and attempt == 0:
                try:
                    wait = float(resp.headers.get("ratelimit-reset", "60")) + 1
                except ValueError:
                    wait = 61.0
                await asyncio.sleep(min(wait, MAX_WAIT))
                continue
            resp.raise_for_status()
            return _hits(resp.json())
        except (httpx.HTTPError, ValueError) as e:
            logger.debug("OpenReview 检索失败: %s", e)
            return []
    return []


async def search(client: httpx.AsyncClient, title: str, year: Optional[int] = None,
                 want: Optional[Callable[[Hit], bool]] = None) -> List[Hit]:
    """按标题检索。先问更可能有的那个接口;`want` 认可了某条结果就不再问另一个(省限流额度)。"""
    order = (V2, V1) if (year and year >= 2023) else (V1, V2)
    hits: List[Hit] = []
    for base in order:
        got = await _query(client, base, title)
        hits.extend(got)
        if want and any(want(h) for h in got):
            break
    return hits


_SIDE_TRACK = re.compile(r"workshop|findings|tutorial|companion|demo|student|abstract|doctoral",
                         re.IGNORECASE)
_MAIN_TRACK = re.compile(r"\d+|poster|oral|spotlight|main|notable[\w\s%-]*", re.IGNORECASE)


def usable_bibtex(hit: Hit) -> Optional[str]:
    """这条记录能不能当作"正式发表版"的 BibTeX 用;不能则返回 None。"""
    if _NOT_ACCEPTED.search(hit.bibtex) or _NOT_ACCEPTED.search(hit.venue or ""):
        return None
    entry = parse_entry(hit.bibtex)
    kind = (entry.get("ENTRYTYPE") or "").lower()
    if kind not in ("inproceedings", "article"):
        return None                         # 被拒/在审的投稿是 @misc
    if hit.official:
        return hit.bibtex
    # DBLP 镜像:期刊名是 ISO 缩写(Soft Comput.),不合统一格式;只用认得缩写的会议记录
    if kind != "inproceedings":
        return None
    booktitle = str(entry.get("booktitle") or "")
    # "ICLR (Workshop)"、"EMNLP (Findings)" 不是主会;括号里只有分卷号或 Poster/Oral 才算主会
    if _SIDE_TRACK.search(booktitle) or any(
            not _MAIN_TRACK.fullmatch(part.strip()) for part in re.findall(r"\((.*?)\)", booktitle)):
        return None
    short = re.sub(r"\s*\(.*?\)", "", booktitle).strip().upper()
    full = _BOOKTITLES.get(short)
    if not full:
        return None
    return normalize_bibtex(set_field(hit.bibtex, "booktitle", full))
