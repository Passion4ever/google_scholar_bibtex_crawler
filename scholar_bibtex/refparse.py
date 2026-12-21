"""把一行输入解析成"引用对象"。

用户的真实输入多是整条参考文献(标题 + 作者 + 期刊卷期页 + 年)。这里只负责把
**标题**拆出来(检索要用),其余部分原样留作 context —— 核对时拿候选的作者/年份
去 context 里找,不需要把每个字段都解析对。
"""
import re
from dataclasses import dataclass
from typing import Optional, Tuple

from .classify import classify

# GB/T 7714 文献类型标记:[J] [C] [M] [D] … 及 [J/OL] [EB/OL] 等
_GBT_MARK = re.compile(r"\[(?:[JCMDRNSPZA]|EB|DB|CP)(?:/OL)?\]")

# "标题. 姓, 名, …":标题后的句点不能是单字母缩写(Robert A.),其后须是"姓, 名"
_TITLE_THEN_AUTHORS = re.compile(
    r"^(.*?)(?<![\s.,][A-Z])\.\s+(?=([A-Za-zÀ-ÿ][\w'’\-À-ÿ ]*),\s+[^\W\d])")

# 列表编号前缀:"[12] "、"12. "、"(3) "
_LIST_PREFIX = re.compile(r"^\s*(?:\[\d+\]|\(\d+\)|\d{1,3}[.)])\s+")

# 看起来是作者名单而不是标题(APA / IEEE / Vancouver / MLA 都是作者在前)
_AUTHORISH = re.compile(
    r"\bet al\b"
    r"|[^\W\d][\w'’\-]+,\s*[A-Z]\.(?:[\s-]*[A-Z]\.)*\s*(?:,|&|\band\b|$)"   # "Vaswani, A.," (APA)
    r"|^[A-Z]\.(?:\s|$)"                                           # "A. Vaswani" (IEEE)
    r"|^[^\W\d][\w'’\-]+ [A-Z]{1,3}(?:, [^\W\d][\w'’\-]+ [A-Z]{1,3}\b|$)")   # "Jumper J, Evans R"

# 作者在前的几种写法里,标题的位置
_APA = re.compile(r"^(.{3,}?)\s*\((?:19|20)\d{2}[a-z]?(?:,[^)]*)?\)[.,]?\s+(.+)$")
_QUOTED = re.compile(r"^(.{3,}?)[\"“]([^\"“”]{15,}?)[,.]?[\"”]")
_SENTENCE_END = re.compile(r"(?<=[.?!])\s+")
_ARXIV_ID = re.compile(r"\b\d{4}\.\d{4,5}(?:v\d+)?\b")

_SURNAME_FIRST = re.compile(r"^([A-Za-zÀ-ÿ][\w'’\-À-ÿ ]*),\s+[^\W\d]")

_PAGE_RANGE = re.compile(r"\d+\s*[–—-]+\s*\d+")
_YEAR = re.compile(r"\b(?:19|20)\d{2}\b")
_PREPRINT = re.compile(
    r"arxiv|biorxiv|medrxiv|chemrxiv|preprint|research square|ssrn", re.IGNORECASE)


@dataclass(frozen=True)
class Ref:
    raw: str
    doi: Optional[str] = None
    title: str = ""
    context: str = ""          # 行内非标题部分;"" 表示不带上下文
    first_surname: str = ""    # 行内第一作者的姓,认不出为 ""
    has_authors: bool = False
    years: Tuple[int, ...] = ()
    cites_preprint: bool = False

    @property
    def has_context(self) -> bool:
        return bool(self.context)


def _years(context: str) -> Tuple[int, ...]:
    """context 里的年份(先去掉页码范围,免得 1929–1958 被当成年份)。"""
    text = _ARXIV_ID.sub(" ", _PAGE_RANGE.sub(" ", context))    # arXiv:2006.11239 不是 2006 年
    return tuple(sorted({int(y) for y in _YEAR.findall(text)}))


def _gbt_surname(authors: str) -> str:
    """GB/T 作者段("Lespinet O, Labedan B" / "张三, 李四")里第一作者的姓。"""
    authors = authors.strip()
    if authors.lower().startswith("the "):
        return ""                      # 机构作者:The UniProt Consortium
    if "," not in authors and len(authors.split()) > 3:
        return ""
    first = re.split(r"[,,]", authors)[0].strip()
    return first.split()[0] if first else ""


def _lead_surname(authors: str) -> str:
    """作者在前的写法里第一作者的姓:"Vaswani, A." / "A. Vaswani et al." / "Jumper J, Evans R"。"""
    first = re.split(r",|&|\band\b|\bet al\b", authors.strip(), maxsplit=1)[0].strip()
    m = re.match(r"^(?:[A-Z]\.[\s-]*)+(.+)$", first)          # 首字母在前:A. Vaswani
    if m:
        return m.group(1).strip()
    m = re.match(r"^(\S+) [A-Z]{1,3}$", first)                 # 首字母在后:Jumper J
    return m.group(1) if m else first


def _first_sentence(text: str) -> str:
    title = _SENTENCE_END.split(text.strip(), maxsplit=1)[0].strip()
    return title[:-1] if title.endswith(".") else title


_NOT_AUTHORS = re.compile(r"^(?:reply|response|comment|commentary|re|erratum|correction|corrigendum)\b",
                          re.IGNORECASE)
_INITIAL_END = re.compile(r"(?:^|[\s.,&-])[A-Z]$|\bet al$")


def _author_first(text: str):
    """作者在前的写法:返回 (标题, 第一作者的姓),认不出返回 None。

    只认"像一条完整参考文献"的行:要有年份,开头不能是 Reply to … 这类标题用语 ——
    否则带句点或引号的裸标题会被拆错。
    """
    if not _YEAR.search(text) or _NOT_AUTHORS.match(text):
        return None
    m = _QUOTED.match(text)                                   # IEEE / MLA:标题在引号里
    if m and (_AUTHORISH.search(m.group(1)) or m.group(1).rstrip()[-1:] in ".,"):
        return m.group(2).strip(), _lead_surname(m.group(1))
    m = _APA.match(text)                                      # APA:作者 (年). 标题. 期刊
    if m and _AUTHORISH.search(m.group(1)):
        return _first_sentence(m.group(2)), _lead_surname(m.group(1))
    m = re.match(r"^(.{3,}?[A-Z]\.):\s+(.+)$", text)          # Springer:Kingma, D.P., Ba, J.: 标题. In: …
    if m and _AUTHORISH.search(m.group(1)):
        return _first_sentence(m.group(2)), _lead_surname(m.group(1))
    # Vancouver / Nature:作者. 标题. 期刊 …  —— 作者段里的句点都跟在首字母缩写或 et al 后面
    pieces = text.split(". ")
    for i in range(1, len(pieces) - 1):
        piece = pieces[i].rstrip(".")
        if (_INITIAL_END.search(pieces[i - 1].rstrip(".")) and _INITIAL_END.search(piece)
                and len(piece.split()) <= 3):
            continue                                          # 这一段还是作者(W / & Hassabis, D)
        head = ". ".join(pieces[:i])
        if _AUTHORISH.search(head) or _AUTHORISH.search(head + "."):
            rest = ". ".join(pieces[i:])
            if len(rest.split()) >= 3:
                return _first_sentence(rest), _lead_surname(head)
        break
    return None


def _build(raw: str, title: str, first_surname: str, has_authors: bool) -> Ref:
    title = title.strip()
    context = raw.replace(title, " ", 1).strip() if title else raw
    return Ref(raw=raw, title=title, context=context,
               first_surname=first_surname.strip(), has_authors=has_authors,
               years=_years(context), cites_preprint=bool(_PREPRINT.search(context)))


def parse_ref(line: str) -> Ref:
    raw = line.strip()

    # 1. DOI / "标题 | DOI"
    kind, value = classify(raw)
    if kind == "doi":
        title = raw.rsplit("|", 1)[0].strip() if "|" in raw else ""
        return Ref(raw=raw, doi=value, title=title)

    text = _LIST_PREFIX.sub("", raw, count=1)      # 编号不属于标题;raw 保持原样(续跑靠它对应)

    # 2. GB/T 7714:作者. 标题[J]. 期刊, 年, 卷(期): 页.
    m = _GBT_MARK.search(text)
    if m and m.start() > 0:
        head = text[:m.start()].strip()
        if ". " in head:
            authors, title = head.split(". ", 1)
            return _build(raw, title, _gbt_surname(authors), True)
        sm = re.search(r"[.．](?!\d)(?=\S)", head)            # 知网式:句点后不空格
        if sm and sm.start() > 0:
            return _build(raw, head[sm.end():], _gbt_surname(head[:sm.start()]), True)
        return _build(raw, head, "", False)

    # 3. 标题. 姓, 名, 姓, 名. 期刊 …, 年.
    m = _TITLE_THEN_AUTHORS.match(text)
    if m and (len(m.group(1).strip()) < 3 or re.match(r"^(?:[A-Z]\.\s*)+", m.group(1))):
        m = None                                   # "K. He, X. Zhang, …":开头是首字母,不是标题
    if m and not _AUTHORISH.search(m.group(1)):
        return _build(raw, m.group(1), m.group(2), True)

    # 3b. 作者在前:APA / IEEE / MLA / Vancouver
    found = _author_first(text)
    if found and len(found[0].split()) >= 2:
        return _build(raw, found[0], found[1], True)

    # 4. 其它"标题. 其余"形式(如机构作者:标题. The UniProt Consortium. 期刊 …)。
    #    句点不一定是标题边界("known drugs. 1. Molecular frameworks"、"E. coli"),
    #    所以要求:前半像标题而不像作者名单,后半以大写/数字开头且带年份。
    body = text[:-1] if text.endswith(".") else text
    if not m and ". " in body:
        title, rest = body.split(". ", 1)
        rest = rest.lstrip()
        if (len(title.split()) >= 2 and not _AUTHORISH.search(title)
                and rest and (rest[0].isupper() or not rest[0].isalpha())
                and _YEAR.search(_PAGE_RANGE.sub(" ", rest))):
            sm = _SURNAME_FIRST.match(rest)
            if sm:
                return _build(raw, title, sm.group(1), True)
            second = rest.split(". ", 1)[0]
            has_authors = ". " in rest and not re.search(r"\d", second)
            return _build(raw, title, "", has_authors)

    # 5. 纯标题,或认不出的格式:整行当标题,不带上下文。
    #    核对时改看"候选标题是否包含在整行里",并要求作者、年份都能在行里找到。
    return Ref(raw=raw, title=text)
