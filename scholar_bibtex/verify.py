"""拿输入行自带的信息核对一条候选 BibTeX。

输入行是裁判,不是数据来源:只判断"这条候选是不是输入行引用的那篇、那个版本",
不从输入行往 BibTeX 里补任何事实。API 结果和谷歌学术结果共用这套规则。
"""
import re
from dataclasses import dataclass, field
from typing import List, Optional

import bibtexparser
from bibtexparser.bparser import BibTexParser
from bibtexparser.customization import splitname
from bibtexparser.latexenc import latex_to_unicode
from rapidfuzz import fuzz

from .matching import _NUMBERS, _PREPRINT_DOI, normalize_title, score_titles
from .normalize import fold_text as fold  # noqa: F401  (对外仍叫 verify.fold)
from .refparse import Ref, _PREPRINT as _CITES_PREPRINT, _years

_PREPRINT_VENUE = re.compile(
    r"arxiv|biorxiv|medrxiv|chemrxiv|\bcorr\b|research square|preprint", re.IGNORECASE)

def parse_entry(bibtex: str) -> dict:
    """解析出第一条条目;解析失败返回 {}。容忍裸 month=July。"""
    try:
        parser = BibTexParser(common_strings=True)
        parser.ignore_nonstandard_types = False
        parser.interpolate_strings = False
        db = bibtexparser.loads(bibtex or "", parser=parser)
        return dict(db.entries[0]) if db.entries else {}
    except Exception:
        return {}


def is_preprint_entry(entry: dict) -> bool:
    if (entry.get("ENTRYTYPE") or "").lower() in ("misc", "unpublished"):
        return True
    for key in ("journal", "booktitle", "publisher", "howpublished"):
        if _PREPRINT_VENUE.search(str(entry.get(key) or "")):
            return True
    return bool(_PREPRINT_DOI.match(str(entry.get("doi") or "")))


def _mark(value: Optional[bool]) -> str:
    return "–" if value is None else ("✓" if value else "✗")


@dataclass
class Check:
    title_score: float = 0.0
    title: bool = False
    title_exact: bool = False          # 顺序敏感相似度达标 → 可采用输入行的标题写法
    author: Optional[bool] = None      # None = 无法检查
    year: Optional[bool] = None
    year_exact: Optional[bool] = None  # 年份完全一致(year 为 True 但差一年时为 False)
    version: Optional[bool] = None
    is_preprint: bool = False
    problems: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)

    @property
    def accepted(self) -> bool:
        return (self.title and self.author is not False
                and self.year is not False and self.version is not False)

    def summary(self) -> str:
        return (f"title{_mark(self.title)} author{_mark(self.author)} "
                f"year{_mark(self.year)} version{_mark(self.version)}")


def _first_surname(author_field: str) -> str:
    first = re.split(r"\s+and\s+", author_field.strip())[0]
    if not first:
        return ""
    try:
        parts = splitname(latex_to_unicode(first))
    except Exception:
        return ""
    return " ".join(parts.get("last", []))


def _entry_year(entry: dict) -> Optional[int]:
    m = re.search(r"(?:19|20)\d{2}", str(entry.get("year") or ""))
    return int(m.group(0)) if m else None


def title_match(ref: Ref, cand_title: str, high: float = 95.0):
    """候选标题与输入行的相似度。返回 (分数, 是否"写法一致")。

    "写法一致" = 顺序敏感相似度达标;只有这时才可以采用输入行的标题写法。
    """
    if not ref.title:                       # 纯 DOI 输入:没有可比的标题
        return 100.0, False
    if not cand_title:
        return 0.0, False
    score = score_titles(ref.title, cand_title)
    exact = score >= high
    if not exact and not ref.doi:
        # 认不出格式(或拆错了)的行:看候选标题是否被整行包含。
        # 这样得到的"通过"较弱,verify() 会改用整行严格核对作者和年份。
        cand_n, raw_n = normalize_title(cand_title), normalize_title(ref.raw)
        # 候选标题里的编号必须都在行里出现("… in 2025" 不算包含在引 2024 版的行里)
        numbers_ok = set(_NUMBERS.findall(cand_n)) <= set(_NUMBERS.findall(raw_n))
        if numbers_ok and len(cand_n) >= 25 and len(raw_n) >= len(cand_n) + 10:
            partial = fuzz.partial_ratio(cand_n, raw_n)
            if partial >= high:             # 只有真的"包含"才算数;部分重合不抬高分数
                score = partial
    return score, exact


def verify(ref: Ref, bibtex: str, high: float = 95.0) -> Check:
    entry = parse_entry(bibtex)
    c = Check(is_preprint=is_preprint_entry(entry))

    # 标题
    cand_title = str(entry.get("title") or "")
    c.title_score, c.title_exact = title_match(ref, cand_title, high)
    c.title = c.title_score >= high
    if not c.title:
        c.problems.append(f"标题相似度 {c.title_score:.0f}")

    # 标题只是"包含在整行里":没有可靠的字段划分,改用整行核对,且作者、年份必须对得上
    contained = c.title and not c.title_exact and bool(ref.title) and not ref.doi
    if contained:
        context, years, has_context, has_authors = ref.raw, _years(ref.raw), True, True
        cites_preprint = bool(_CITES_PREPRINT.search(ref.raw))
    else:
        context, years, has_context, has_authors = (
            ref.context, ref.years, ref.has_context, ref.has_authors)
        cites_preprint = ref.cites_preprint

    # 版本(先算,预印本降级时不再比年份)
    if has_context:
        if c.is_preprint and not cites_preprint:
            c.version = False
        else:
            c.version = True
            if cites_preprint and not c.is_preprint:
                c.notes.append("输入引用预印本,来源为正式版")

    # 作者
    surname = _first_surname(str(entry.get("author") or ""))
    if has_authors and surname:
        pattern = r"(?<!\w)" + re.escape(fold(surname)) + r"(?!\w)"
        if re.search(pattern, fold(context)):
            c.author = True
        elif contained or ref.first_surname:
            c.author = False
            c.problems.append(f"第一作者对不上(来源: {surname})")
        # 否则:行里的作者是机构等认不出个人姓氏的写法 → 无法检查(保持 None)
    elif contained:
        c.author = False
        c.problems.append("来源没有作者信息,无法核对")

    # 年份
    ey = _entry_year(entry)
    if years and ey is not None and c.version is not False:
        nearest = min(years, key=lambda y: abs(y - ey))
        c.year_exact = nearest == ey
        c.year = c.year_exact if contained else abs(nearest - ey) <= 1
        if not c.year:
            c.problems.append(f"年份对不上(来源: {ey})")
        elif not c.year_exact:
            c.notes.append(f"年份: 来源 {ey} / 输入 {nearest}")

    if c.version is False:
        c.problems.append("只找到预印本版")
    return c
