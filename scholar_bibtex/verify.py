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
from .refparse import Ref, _ARXIV_ID, _PREPRINT as _CITES_PREPRINT, _years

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


# ---------------------------------------------------------------------------
# 逐项对照:卷、期、页码、作者名单、期刊/会议名。
# 这些只产生"出入"提示(% NOTE),不影响是否采纳 —— 目的是让人工核对时只看有出入的地方。
# ---------------------------------------------------------------------------
_NOISE = re.compile(r"\b10\.\d{4,9}/\S+|https?://\S+|\bISSN[:\s]*\S+|\bISBN[:\s]*\S+", re.IGNORECASE)
_PG = r"[A-Za-z]{0,2}\d+[A-Za-z]?"
_RANGE = re.compile(r"(?<![\w.])(" + _PG + r")\s*[–—-]+\s*(" + _PG + r")(?!\w)")
_VOL_ISSUE = re.compile(
    r"(?<![\w.])(\d{1,4})\s*\(\s*([A-Za-z]{0,10}[._]?\s?\d+[A-Za-z]?(?:\s*[–—/-]+\s*\d+)?)\s*\)")
_VOL_ONLY = re.compile(r"(?<![\w.(])(\d{1,4})\s*[,:;]\s*(?=[A-Za-z]{0,2}\d+\s*[–—-])")
_VOL_PAGE = re.compile(r"(?<![\w.(–—/-])(\d{1,4})\s*[:,]\s*(" + _PG + r")(?!\s*[–—-]\s*\w)(?![\w)(])")
_VOL_BARE = re.compile(r"(?<!\w)([^\W\d_]+)[.)]?\s+(\d{1,4})\s*(?=[,:;.]|$)")
_AFTER = re.compile(r"\s*[,:;.]?\s*(" + _PG + r")(?:\s*[–—-]+\s*(" + _PG + r"))?(?![\w)(])")
_L_VOL = re.compile(r"\bvol(?:ume)?s?\.?\s*(\d+)|第\s*(\d+)\s*卷", re.IGNORECASE)
_L_NO = re.compile(r"\b(?:no|nr|iss|issue|number)s?\s*\.?\s*(\d+(?:\s*[–—/-]+\s*\d+)?)|第\s*(\d+)\s*期",
                   re.IGNORECASE)
_L_PP = re.compile(r"\b(?:pp\.?|p\.|pages?)\s*(" + _PG + r")(?:\s*[–—-]+\s*(" + _PG + r"))?",
                   re.IGNORECASE)
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_MONTH_BEFORE = re.compile(_MONTH + r"\s*$", re.IGNORECASE)
_MONTH_AFTER = re.compile(r"\s*,?\s*" + _MONTH + r"(?![a-z])", re.IGNORECASE)
_NOT_VOLUME_WORD = re.compile(
    r"^(?:pp?|pages?|no|nr|vol|volume|art|article|ch|chapter|ed|edn|edition|part|" + _MONTH + r")$",
    re.IGNORECASE)
_PARTICLES = {"van", "von", "der", "den", "del", "della", "dos", "das", "bin", "ibn", "ter", "ten"}
_ET_AL = re.compile(r"\bet\.? al\b|等[.,,。 ]|等$", re.IGNORECASE)
_STOP = {"the", "of", "on", "in", "for", "and", "an", "a", "to", "at", "de", "la", "le", "des",
         "der", "und", "et"}
_VENUE_DROP = _STOP | {"proceedings", "proc", "annual", "volume", "vol"}
_ORDINAL = re.compile(
    r"^(?:(?:twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety)\w*|first|second|third|fourth|"
    r"fifth|sixth|seventh|eighth|ninth|tenth|eleventh|twelfth|\w+teenth|twentieth|thirtieth)$")

# 知名会议:缩写 ↔ 全称(含 IEEE 式缩写)。两边都认得出是哪个会议时,直接比是不是同一个 ——
# 光数相同的词会把 ICML 和 ICLR、CVPR 和 ICCV 当成一回事。
_CONFS = [(name, re.compile(pattern, re.IGNORECASE)) for name, pattern in (
    ("ICLR", r"\bICLR\b|learning\s+represent"),
    ("ICML", r"\bICML\b|int\w*\.?\s+conf\w*\.?\s+(?:on\s+)?mach\w*\.?\s+learn"),
    ("NeurIPS", r"\bNeurIPS\b|\bNIPS\b|neural\s+inf\w*\.?\s+process"),
    ("CVPR", r"\bCVPR\b|comput\w*\.?\s+vis\w*\.?\s+(?:and\s+|&\s+)?pattern\s+recog"),
    ("ICCV", r"\bICCV\b|int\w*\.?\s+conf\w*\.?\s+(?:on\s+)?comput\w*\.?\s+vis\w*\.?"
             r"(?!\s+(?:and\s+|&\s+)?pattern)"),
    ("ECCV", r"\bECCV\b|europ\w*\.?\s+conf\w*\.?\s+(?:on\s+)?comput\w*\.?\s+vis"),
    ("AAAI", r"\bAAAI\b"),
    ("IJCAI", r"\bIJCAI\b|joint\s+conf\w*\.?\s+(?:on\s+)?artif\w*\.?\s+intell"),
    ("ACL", r"\bACL\b|annual\s+meeting\s+of\s+the\s+association\s+for\s+computational\s+linguistics"),
    ("EMNLP", r"\bEMNLP\b|empirical\s+methods\s+in\s+natural\s+language"),
    ("NAACL", r"\bNAACL\b|north\s+american\s+chapter"),
    ("KDD", r"\bKDD\b|\bSIGKDD\b|knowledge\s+discovery\s+(?:and|&)\s+data\s+mining"),
    ("UAI", r"\bUAI\b|uncertainty\s+in\s+artificial\s+intelligence"),
    ("AISTATS", r"\bAISTATS\b|artificial\s+intelligence\s+and\s+statistics"),
    ("COLT", r"\bCOLT\b|conference\s+on\s+learning\s+theory"),
    ("ICASSP", r"\bICASSP\b|acoustics,?\s+speech,?\s+(?:and\s+)?signal\s+process"),
    ("SIGIR", r"\bSIGIR\b"),
    ("WWW", r"\bWWW\b|world\s+wide\s+web\s+conf|the\s+web\s+conf"),
    ("MICCAI", r"\bMICCAI\b|medical\s+image\s+computing"),
    ("ICRA", r"\bICRA\b|conf\w*\.?\s+(?:on\s+)?robot\w*\.?\s+(?:and\s+|&\s+)?autom"),
    ("ISMB", r"\bISMB\b|intelligent\s+systems\s+for\s+molecular\s+biology"),
    ("RECOMB", r"\bRECOMB\b"),
)]
# 会议的"副产品":研讨会、Findings 等,和主会不是一回事
_SIDE_TRACK = re.compile(
    r"workshop|findings|tutorial|companion|\bdemos?\b|demonstration|extended\s+abstract|"
    r"student\s+(?:research|abstract)|tiny\s+paper|blog\s*post|doctoral", re.IGNORECASE)
_LEAD_OK = {"proceedings", "proc", "annual", "international", "intl", "int", "ieee", "acm", "cvf"}
_TAIL_OK = {"usa", "u", "s"}


def _tokens(text: str) -> List[str]:
    return re.findall(r"[^\W\d_]+", fold(text))


def _conf_ids(text: str) -> set:
    return {name for name, pattern in _CONFS if pattern.search(text)}


def _venue_words(venue: str) -> List[str]:
    return [w for w in _tokens(venue)
            if len(w) >= 2 and w not in _VENUE_DROP and not _ORDINAL.match(w)]


def _abbrev(t: str, w: str) -> bool:
    """行里的词 t 能否是来源词 w 的同一个词(相同、单复数、缩写:Chem / Natl / J)。"""
    if t == w:
        return True
    if len(t) >= 3 and len(w) >= 3 and (w.startswith(t) or (t.startswith(w) and len(t) - len(w) <= 2)):
        return True
    if t[0] != w[0] or len(t) >= len(w):
        return False
    rest = iter(w)
    return all(ch in rest for ch in t)          # 首字母相同的子序列:Natl ↔ National


def _venue_span(words: List[str], ctx: str):
    """来源名的词在行里连着出现的那一段:(起, 止, 对上的词数);找不到返回 None。"""
    toks = [(fold(m.group()), m.start(), m.end())
            for m in re.finditer(r"\d+[^\W\d_]*|[^\W\d_]+", ctx)]
    toks = [t for t in toks if t[0] and not t[0][0].isdigit()]      # "38th" 不是词
    best = None
    for i, (t, start, end) in enumerate(toks):
        if t in _VENUE_DROP:
            continue
        for j, w in enumerate(words):
            if not _abbrev(t, w) or (len(words) == 1 and len(t) < min(4, len(w))):
                continue
            matched, strong, k, l, stop = 1, len(t) >= 3, i, j, end
            while True:
                k += 1
                while k < len(toks) and toks[k][0] in _VENUE_DROP:
                    k += 1
                l += 1
                if k >= len(toks) or l >= len(words):
                    break
                if _abbrev(toks[k][0], words[l]):
                    pass
                elif l + 1 < len(words) and _abbrev(toks[k][0], words[l + 1]):
                    l += 1                                          # 行里省了一个词
                elif k + 1 < len(toks) and _abbrev(toks[k + 1][0], words[l]):
                    k += 1                                          # 行里多了一个词
                else:
                    break
                matched, stop = matched + 1, toks[k][2]
                strong = strong or len(toks[k][0]) >= 3
            # 全是单个字母的"对上"多半是作者名的首字母,不算
            if strong and (best is None or matched > best[2]):
                best = (start, stop, matched)
    return best


def _initialism_in(venue: str, ctx: str) -> bool:
    """行里是否用了来源名的首字母缩写(JMLR、PNAS、TPAMI)。"""
    words = [w for w in re.findall(r"[^\W\d_]+", venue) if w.lower() not in _STOP]
    forms = {"".join(w[0] for w in words).upper()}
    if len(words) > 1 and words[0].isupper():                       # IEEE Transactions on … → T…
        forms.add("".join(w[0] for w in words[1:]).upper())
    return any(len(f) >= 3 and re.search(r"(?<![A-Za-z])" + re.escape(f) + r"(?![A-Za-z])", ctx)
               for f in forms)


def venue_match(ref: Ref, entry: dict, hints=(), context: Optional[str] = None) -> Optional[bool]:
    """来源的期刊/会议名和输入行里写的是不是同一个。None = 没法比。

    容忍叫法差异(缩写、首字母缩写、省略 Proceedings of the),但两个方向都要对得上:
    来源是 Nature、行里是 Nature Communications 不算同一个。
    """
    venue = latex_to_unicode(str(entry.get("journal") or entry.get("booktitle") or "")).strip()
    ctx = ref.context if context is None else context
    words = _venue_words(venue)
    if not ctx or not words:
        return None
    theirs, mine = _conf_ids(" ".join([venue, *[h for h in hints if h]])), _conf_ids(ctx)
    if theirs and mine:
        return bool(theirs & mine)
    if _initialism_in(venue, ctx):
        return True
    span = _venue_span(words, ctx)
    if span is None or span[2] / len(words) < 0.6:
        return False
    # 行里的名字比来源的长(Briefings in | Bioinformatics、Nature | Communications)→ 是另一个刊物
    small = r"(?:(?:of|in|on|the|for|and|&)[ \t]+)*"
    before = re.search(r"(?<!\w)([^\W\d_]+)[ \t]+" + small + r"$", ctx[:span[0]])
    if before and before.group(1).lower() not in _STOP | _LEAD_OK:
        return False
    after = re.match(r"[ \t]+" + small + r"([^\W\d_]+)", ctx[span[1]:])
    if after and after.group(1)[0].isupper() and after.group(1).lower() not in _TAIL_OK:
        return False
    return True


def same_venue(ref: Ref, entry: dict, hints=()) -> bool:
    """严格版:用来决定"这条会议记录是不是行里引的那个正式版"。研讨会/Findings 与主会不通用。"""
    venue = " ".join([str(entry.get("journal") or entry.get("booktitle") or ""),
                      *[h for h in hints if h]])
    if bool(_SIDE_TRACK.search(venue)) != bool(_SIDE_TRACK.search(ref.context)):
        return False
    return venue_match(ref, entry, hints) is True


def _surname_in(surname: str, context: str) -> bool:
    """这个姓是否出现在行里。复姓的词序可以不同(Garcia Satorras ↔ Satorras, Víctor Garcia)。"""
    f, folded = fold(surname), fold(context)
    if not f.strip():
        return False
    if re.search(r"(?<!\w)" + re.escape(f) + r"(?!\w)", folded):
        return True
    parts = [p for p in re.findall(r"[^\W\d_]+", f) if len(p) >= 2]
    have = set(re.findall(r"[^\W\d_]+", folded))
    return len(parts) >= 2 and all(p in have for p in parts)


def _author_names(author_field: str) -> List[str]:
    return [n.strip() for n in re.split(r"\s+and\s+", author_field.strip())
            if n.strip() and n.strip().lower() != "others"]


def _name_tokens(author_field: str) -> List[List[str]]:
    """每位作者名字里的全部词(去掉首字母缩写)。"""
    return [[t for t in _tokens(latex_to_unicode(n)) if len(t) >= 3]
            for n in _author_names(author_field)]


def _surnames(author_field: str) -> List[str]:
    out = []
    for name in _author_names(author_field):
        try:
            last = " ".join(splitname(latex_to_unicode(name), strict_mode=False).get("last") or [])
        except Exception:
            last = ""
        out.append(last or name)
    return out


def _clean(value) -> str:
    """卷/期的比较形式:去 LaTeX 转义、空白和下划线,统一连接号,05 ↔ 5,Supplement ↔ Suppl。"""
    text = re.sub(r"[\\{}]", "", str(value or ""))
    text = re.sub(r"[\s_.]+", "", re.sub(r"[–—]+|-+", "-", text)).lower()
    text = re.sub(r"supplement|supp(?!l)", "suppl", text)
    text = re.sub(r"^9000(\d)$", r"suppl\1", text)          # 牛津系期刊把增刊 1 记成 90001
    return str(int(text)) if text.isdigit() else text


def _page_pair(first: str, last: str):
    """页码的比较形式。起始页比"数字 + 字母"(D129 与 129D 算一样),终止页只比数字。"""
    fd, ld = re.sub(r"\D", "", first), re.sub(r"\D", "", last)
    if len(ld) < len(fd):
        ld = fd[:len(fd) - len(ld)] + ld                    # 2329–38 → 2329–2338
    return (fd, "".join(sorted(re.sub(r"[\d]", "", first).lower()))), ld


def _is_year(token: str) -> bool:
    return token.isdigit() and len(token) == 4 and 1800 <= int(token) <= 2100


def _line_ranges(context: str):
    """行里像起止页码的范围(去掉日期 "August 13–17"、年份区间 "2015–2016"、括号里的期号)。"""
    ctx = _NOISE.sub(" ", context)
    out = []
    for r in _RANGE.finditer(ctx):
        if ctx[r.end():].lstrip().startswith(")"):
            continue
        if _MONTH_BEFORE.search(ctx[:r.start()]) or _MONTH_AFTER.match(ctx, r.end()):
            continue
        if _is_year(r.group(1)) and _is_year(r.group(2)):
            continue
        out.append(r)
    return out


def line_has_pages(ref: Ref) -> bool:
    """输入行里有没有写起止页码。"""
    return bool(ref.has_context and _line_ranges(ref.context))


def _line_numbers(context: str, years):
    """从行里读出 (卷, 期, 页码);页码是 (起, 止) 或 (单页/文章号, None)。读不出的为 None。"""
    ctx = _ARXIV_ID.sub(" ", _NOISE.sub(" ", context))
    years = set(years or ())

    def year(token: str) -> bool:
        return _is_year(token) and (int(token) in years or not years)

    vol = issue = pages = None
    m = _L_VOL.search(ctx)                                   # 明写的 vol. / no. / pp.
    if m:
        vol = m.group(1) or m.group(2)
    m = _L_NO.search(ctx)
    if m:
        issue = m.group(1) or m.group(2)
    m = _L_PP.search(ctx)
    if m:
        pages = (m.group(1), m.group(2))
    if vol is None:
        vi = next((m for m in _VOL_ISSUE.finditer(ctx) if not year(m.group(1))), None)
        if vi:                                               # 24(20), 2329–2338
            vol = vi.group(1)
            if issue is None and not year(vi.group(2)):      # "30 (2017)":括号里是年份
                issue = vi.group(2)
            after = _AFTER.match(ctx, vi.end())
            if pages is None and after and (after.group(2) or not year(after.group(1))):
                pages = (after.group(1), after.group(2))
        else:
            m = _VOL_ONLY.search(ctx)                        # 529, 484–489
            if m and not year(m.group(1)):
                vol = m.group(1)
            pos = 0
            while vol is None:                               # 7, 312 / 12: e80942
                m = _VOL_PAGE.search(ctx, pos)
                if not m:
                    break
                if not year(m.group(1)) and not year(m.group(2)):
                    vol = m.group(1)
                    pages = pages or (m.group(2), None)
                pos = m.end(1)
            if vol is None:                                  # Systems 32, 2019
                for m in _VOL_BARE.finditer(ctx):
                    if not year(m.group(2)) and not _NOT_VOLUME_WORD.match(m.group(1)):
                        vol = m.group(2)
                        break
    if pages is None:
        ranges = _line_ranges(context)
        if ranges:
            pages = (ranges[-1].group(1), ranges[-1].group(2))
    return vol, issue, pages


def _extra_authors(context: str, author_field: str, limit: int) -> List[str]:
    """行里作者段中、来源名单里没有的人名。只在"成对多出来"时才算(中间名的出入不算)。"""
    every = [t for n in _author_names(author_field) for t in _tokens(latex_to_unicode(n))]
    known = {t for t in every if len(t) >= 2}
    initials = {t for t in every if len(t) == 1}            # 来源只给了首字母的名字
    toks = [(m.group(), fold(m.group()), m.start(), m.end())
            for m in re.finditer(r"[^\W\d_]+", context[:limit])]

    def is_known(f: str) -> bool:
        return f in known or (len(f) >= 3 and any(
            len(k) >= 3 and (k.startswith(f) or f.startswith(k)) for k in known))
    hits = [i for i, t in enumerate(toks) if len(t[1]) >= 3 and is_known(t[1])]
    if not hits:
        return []
    # 作者段 = 开头到最后一个认得的名字,再延到这句结束(名单末尾多出来的人也在里面)
    end = toks[hits[-1]][3]
    sentence = re.search(r"\.(?:\s|$)", context[end:limit])
    end = end + sentence.start() if sentence else end
    region = [t for t in toks if t[3] <= end]

    def odd(i: int) -> bool:
        raw, f = region[i][0], region[i][1]
        if not (len(f) >= 3 and raw[0].isupper() and f not in _PARTICLES
                and f not in ("and", "et", "al") and not is_known(f)):
            return False
        # "Porter, Craig":紧挨着认得的姓、首字母又对得上来源里的缩写 → 是那个人的名字
        beside_known = any(0 <= j < len(region) and region[j][1] in known for j in (i - 1, i + 1))
        return not (f[0] in initials and beside_known)
    out = []
    for i in range(len(region)):
        if not odd(i):
            continue
        near = [j for j in (i - 1, i + 1) if 0 <= j < len(region)]
        if any(odd(j) or len(region[j][1]) <= 2 for j in near):
            out.append(region[i][0])
    return out


def _field_notes(ref: Ref, entry: dict, context: str, years=(), parsed: bool = True) -> List[str]:
    """parsed=False:这一行没拆出字段,context 是整行,只比不依赖字段划分的项目。"""
    notes: List[str] = []

    # 卷 / 期
    line_vol, line_issue, line_pages = _line_numbers(context, years)
    for label, mine, theirs in (("卷", line_vol, entry.get("volume")),
                                ("期", line_issue, entry.get("number"))):
        if mine and theirs and _clean(mine) != _clean(theirs):
            notes.append(f"{label}: 输入 {mine.strip()} / 来源 {_clean_shown(theirs)}")

    # 页码(起止页,或者单独的起始页 / 文章号)
    theirs = str(entry.get("pages") or "").strip()
    if line_pages and theirs:
        a, b = line_pages
        tm = _RANGE.search(re.sub(r"-+", "-", theirs))
        ta, tb = (tm.group(1), tm.group(2)) if tm else (theirs, None)
        if b and tb:
            same = _page_pair(a, b) == _page_pair(ta, tb)
        else:                                               # 有一边只给了起始页:只比起始页
            same = _page_pair(a, a)[0] == _page_pair(ta, ta)[0]
        if not same:
            notes.append(f"页码: 输入 {a}{'–' + b if b else ''} / 来源 {ta}{'–' + tb if tb else ''}")

    # 作者
    author_field = str(entry.get("author") or "")
    names = _surnames(author_field)
    if parsed and ref.has_authors and ref.first_surname and names:
        full = _author_names(author_field)
        first_tokens = set(_tokens(latex_to_unicode(full[0]))) if full else set()
        mine = {t for t in _tokens(ref.first_surname) if len(t) >= 2}
        if mine and first_tokens and not (mine & first_tokens):
            notes.append(f"第一作者: 输入 {ref.first_surname} / 来源 {names[0]}")
    truncated = bool(re.search(r"\s+and\s+others\s*$", author_field.strip()))
    if parsed and ref.has_authors and ref.first_surname and names and not _ET_AL.search(context):
        have = set(_tokens(context))
        tokens = _name_tokens(author_field)

        def listed(i: int, surname: str) -> bool:
            # 来源对姓的划分不一定和行里一样(Sauceda Felix / "Huziel Enoc Sauceda Felix"):
            # 复姓的任一实词出现,或者名字里有两个词都在行里,就算列了这个人
            if _surname_in(surname, context) or any(
                    len(p) >= 3 and p not in _PARTICLES and p in have for p in _tokens(surname)):
                return True
            return i < len(tokens) and sum(t in have for t in set(tokens[i])) >= 2
        missing = [n for i, n in enumerate(names) if not listed(i, n)]
        if missing and len(missing) <= 3:
            notes.append(f"作者: 来源有 {'、'.join(missing)},输入行里没有找到")
        elif missing:
            notes.append(f"作者: 来源共 {len(names)} 位,输入行里只找到 {len(names) - len(missing)} 位")
        if not truncated and len(missing) <= 3:             # 来源自己截断了名单就没法比"多出来的"
            limit = _venue_start(entry, context)
            extra = _extra_authors(context, author_field, limit)
            if extra:
                notes.append(f"作者: 输入行里的 {'、'.join(extra[:4])} 不在来源的作者名单里")

    # 期刊 / 会议名
    if venue_match(ref, entry, context=context) is False:
        venue = str(entry.get("journal") or entry.get("booktitle") or "").strip()
        notes.append(f"期刊/会议名: 来源是 {latex_to_unicode(venue)},输入行里没有对上")
    return notes


def _clean_shown(value) -> str:
    return re.sub(r"[\\{}]", "", str(value)).strip()


def _venue_start(entry: dict, context: str) -> int:
    """行里期刊/会议名开始的位置(作者段到此为止);找不到就是行尾。"""
    venue = latex_to_unicode(str(entry.get("journal") or entry.get("booktitle") or ""))
    starts = [m.start() for _, pattern in _CONFS for m in [pattern.search(context)] if m]
    span = _venue_span(_venue_words(venue), context) if _venue_words(venue) else None
    if span:
        starts.append(span[0])
    return min(starts) if starts else len(context)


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
        if _surname_in(surname, context):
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
    elif c.title and has_context:
        # 是同一篇、同一版本:再逐项对照卷期页、作者名单、期刊名,有出入的记下来给人看
        c.notes.extend(_field_notes(ref, entry, context, years, parsed=not contained))
    return c
