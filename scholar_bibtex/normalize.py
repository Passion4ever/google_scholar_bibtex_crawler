import html
import re
import unicodedata
from typing import Optional

import bibtexparser
from bibtexparser.bwriter import BibTexWriter
from bibtexparser.bparser import BibTexParser
from bibtexparser.customization import splitname
from bibtexparser.latexenc import latex_to_unicode, string_to_latex

# 统一格式:只保留这些字段,并按此顺序输出(其余如 url/month/issn/abstract 一律丢弃)
KEEP_FIELDS = (
    "title", "author", "editor", "journal", "booktitle", "series", "edition",
    "year", "volume", "number", "pages", "publisher", "school", "institution", "doi",
)
_DISPLAY_ORDER = KEEP_FIELDS
_TEXT_FIELDS = ("journal", "booktitle", "series", "publisher", "school", "institution")
_VENUE_FIELDS = ("journal", "booktitle", "series")

# 引用键里跳过的标题停用词(取第一个有意义的词,与 Google Scholar 习惯靠拢)
_STOPWORDS = {
    "a", "an", "the", "de", "of", "on", "in", "for", "and", "with",
    "to", "from", "by", "via", "using",
}

# 期刊/会议名里保持小写的虚词(位于开头时仍大写)
_SMALL_WORDS = {
    "a", "an", "the", "of", "and", "or", "nor", "but", "in", "on", "for", "to",
    "with", "by", "at", "from", "as", "via", "vs", "de", "la", "le", "du", "des",
    "der", "und", "et",
}

# 期刊/会议名里有固定写法的词(来源给成全小写或只首字母大写时改回来)
_VENUE_UPPER = (
    "aaai acl acm acs aistats ai asplos bmc bmj bmvc cikm colt coling cvf cvpr dac dna eacl eccb "
    "eccv ecai ecml embo emnlp febs hpca icaps icassp iccad iccv icde icdm iclr icml icpr icra "
    "icse ieee ijcai ijcnn iros isca ismb jacs jama jmlr kdd lrec miccai naacl nips nlp nsdi osdi "
    "pkdd pldi pmlr pnas popl psb recomb rna rsc siam sigchi siggraph sigir sigkdd sigmod sosp "
    "tacl tpami uai uist uk usa usenix vldb wacv wsdm www").split()
_VENUE_WORDS = {w: w.upper() for w in _VENUE_UPPER}
_VENUE_WORDS.update({w.lower(): w for w in (
    "arXiv bioRxiv medRxiv ChemRxiv CoRR CoNLL eBioMedicine eLife eNeuro GigaScience iScience "
    "mAbs mBio MLSys mSphere mSystems NeurIPS npj PLOS RecSys").split()})

_VENUE_PHRASES = (
    (re.compile(r"\bSIAM Society\b"), "Siam Society"),           # Journal of the Siam Society(暹罗学会)
    (re.compile(r"\bAI Zheng\b"), "Ai Zheng"),                   # 《癌症》
    (re.compile(r"\b(PLo[sS]|PLOS) One\b"), r"\1 ONE"),
)

# NFKD 拆不开的拉丁字母
_SPECIAL = str.maketrans({"ł": "l", "Ł": "L", "ø": "o", "Ø": "O", "đ": "d", "Đ": "D",
                          "ß": "ss", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ı": "i"})


def _decode(text: str) -> str:
    """HTML 实体与 LaTeX 转义 → Unicode(会去掉花括号)。"""
    text = html.unescape(text or "")
    try:
        return latex_to_unicode(text)
    except Exception:
        return text


def fold_text(text: str) -> str:
    """LaTeX 转义解码、去变音、小写 —— 用于姓名比对与引用键。"""
    text = _decode(text).translate(_SPECIAL)
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


_DASHES = str.maketrans({"–": "--", "—": "---", "’": "'", "‘": "'", "“": "``", "”": "''",
                          "…": "..."})

# 重音写法的各种变体:{\'a}  {\'{a}}  \'{a}  \'a  {\v s}  \v{s}  {\'\i},以及 {\ss} {\o} {\l} 这类字母
_SYM = r"\\['`^\"~=.]"
_ALPHA = r"\\[uvHckrbd]"
_LET = r"(?:\\[ij](?![A-Za-z])|[A-Za-z])"
_ACCENT_RE = re.compile(
    r"\{(?:%(s)s\s*|%(a)s\s*)\{%(l)s\}\}"          # {\'{a}}  {\v{s}}
    r"|\{(?:%(s)s\s*|%(a)s\s+)%(l)s\}"             # {\'a}    {\v s}
    r"|(?:%(s)s|%(a)s)\s*\{%(l)s\}"                # \'{a}    \v{s}
    r"|%(s)s%(l)s"                                 # \'a
    r"|\{\\(?:ss|o|O|l|L|aa|AA|ae|AE|oe|OE|i|j)\}"
    % {"s": _SYM, "a": _ALPHA, "l": _LET})
_MATH = re.compile(r"(\$[^$]+\$)")
_GROUP = re.compile(r"(\\[A-Za-z]+\s*)?\{([^{}]*)\}")
_UNESCAPED = re.compile(r"(?<!\\)([&%#_])")
_ENC_ACCENT = re.compile(r"^\{\\.+\}$")
_ENC_COMMAND = re.compile(r"^\\([A-Za-z]+)$")


def _decode_accent(m) -> str:
    try:
        out = latex_to_unicode(m.group(0))
    except Exception:
        return m.group(0)
    return m.group(0) if "\\" in out else out


def _strip_plain_braces(text: str) -> str:
    """去掉只起"保护大小写"作用的花括号({BERT} → BERT);命令的参数(\textit{…})保留。"""
    def repl(m):
        return m.group(0) if m.group(1) else m.group(2)
    prev = None
    while prev != text:
        prev, text = text, _GROUP.sub(repl, text)
    return text


def _encode_char(ch: str) -> str:
    try:
        enc = string_to_latex(ch).strip()
    except Exception:
        return ch
    if not enc.isascii():
        return ch                                   # CJK 等:原样保留
    if _ENC_ACCENT.match(enc):
        # {\'\i} 解码回来是"无点 i + 组合重音",不能往返;现代 LaTeX 直接写 {\'i} 即可
        return enc.replace("\\i}", "i}").replace("\\j}", "j}")
    m = _ENC_COMMAND.match(enc)
    if m:
        # \texttimes 这类是文本命令;其余(\beta \rightarrow …)只能用在数学环境里
        return enc + "{}" if m.group(1).startswith("text") else "$" + enc + "$"
    return ch


def _latex_text(seg: str) -> str:
    seg = _ACCENT_RE.sub(_decode_accent, seg)
    seg = _strip_plain_braces(seg)
    # 落单的无点 i/j(来源丢了重音,如 V{\i}ctor)写成普通字母;带组合重音的并回单个字符
    seg = unicodedata.normalize("NFC", seg.replace("\u0131", "i").replace("\u0237", "j"))
    seg = _UNESCAPED.sub(r"\\\1", seg)
    return "".join(ch if ord(ch) < 128 else _encode_char(ch) for ch in seg)


def to_latex(text: str) -> str:
    """把文本统一成 LaTeX 写法。幂等。

    - 带重音的拉丁字母 → {\'a};希腊字母、箭头等 → $\beta$(它们只能出现在数学环境里)
    - & % # _ 转义(已转义的不重复转)
    - 原有的 $…$ 公式和 \textit{…} 这类命令原样保留;CJK 等转不出的字符原样保留
    """
    text = html.unescape(text or "").translate(_DASHES)
    parts = _MATH.split(text)
    out = "".join(p if i % 2 else _latex_text(p) for i, p in enumerate(parts))
    return out.replace("$$", "")                     # 相邻的 $\alpha$$\beta$ 并成一个公式


def _titlecase_segment(seg: str, first: bool) -> str:
    m = re.match(r"^(\W*)(.*)$", seg, re.DOTALL)
    prefix, body = m.group(1), m.group(2)
    if not body or body[0].isdigit():
        return seg
    if re.search(r"[A-Z]", body[1:]):
        return seg                      # 已有内部大写:IEEE、bioRxiv、eLife
    core = re.sub(r"\W+$", "", body)
    fixed = _VENUE_WORDS.get(core.lower())
    if fixed:
        return prefix + fixed + body[len(core):]    # aaai → AAAI,npj 保持小写
    if len(core) == 1 and core.isupper():
        return seg                      # Physical Review A
    if not first and core.lower() in _SMALL_WORDS:
        return prefix + body[0].lower() + body[1:]
    return prefix + body[0].upper() + body[1:]


def titlecase_venue(name: str) -> str:
    """期刊/会议名统一成"实词首字母大写";已有固定写法的词不动。"""
    if re.match(r"(?i)\s*arxiv preprint\b", name):
        return name                     # "arXiv preprint arXiv:1706.02677" 是固定写法
    words = name.split(" ")
    out = []
    seen_word = False
    for word in words:
        parts = re.split(r"([-/])", word)
        done = []
        for part in parts:
            if part in ("-", "/") or not part:
                done.append(part)
                continue
            done.append(_titlecase_segment(part, first=not seen_word))
            if re.search(r"\w", part):
                seen_word = True
        out.append("".join(done))
    result = " ".join(out)
    for pattern, fixed in _VENUE_PHRASES:       # 固定写法表在个别刊名里是普通词
        result = pattern.sub(fixed, result)
    return result


def _split_edges(piece: str):
    m = re.match(r"^(\W*)(.*?)(\W*)$", piece, re.DOTALL)
    lead, core, trail = m.group(1), m.group(2), m.group(3)
    while trail.startswith(")") and core.count("(") > core.count(")"):
        core, trail = core + ")", trail[1:]     # SO(3) 的右括号属于词本身
    return lead, core, trail


def _needs_protection(core: str) -> bool:
    if not core:
        return False
    if re.search(r"[A-Z]", core[1:]):
        return True
    return bool(re.search(r"[A-Z]", core) and re.search(r"[\d()]", core))


def protect_title_caps(title: str) -> str:
    """给标题里的缩写/驼峰词加花括号,免得 .bst 样式把它们改成小写。$…$ 公式不动。"""
    return "".join(p if i % 2 else _protect_text(p) for i, p in enumerate(_MATH.split(title)))


def _protect_text(title: str) -> str:
    pieces = re.split(r"(\s+|:)", title)
    out = []
    for piece in pieces:
        if not piece or piece.isspace() or piece == ":" or re.search(r"[{}\\]", piece):
            out.append(piece)
            continue
        subs = re.split(r"([-/])", piece)
        edges = [None if s in ("-", "/") or not s else _split_edges(s) for s in subs]
        flags = [bool(e) and _needs_protection(e[1]) for e in edges]
        if any(flags):                   # (M-CSA):同词里的全大写片段一并保护
            flags = [f or (bool(e) and e[1].isupper()) for f, e in zip(flags, edges)]
        done = []
        for s, e, f in zip(subs, edges, flags):
            done.append(f"{e[0]}{{{e[1]}}}{e[2]}" if f else s)
        out.append("".join(done))
    return "".join(out)


def _format_name(name: str) -> str:
    """把单个作者名规整为 `姓, 名`(姓在前,与 Google Scholar 一致)。

    用 BibTeX 的姓名解析规则:无逗号的 `名 姓` 会被翻成 `姓, 名`;
    已是 `姓, 名` 则幂等;介词/复姓/变音保持不变。
    """
    name = name.strip()
    if not name:
        return name
    try:
        p = splitname(name)
    except Exception:
        return name
    last = " ".join(p.get("von", []) + p.get("last", []))
    first = " ".join(p.get("first", []))
    jr = " ".join(p.get("jr", []))
    if not last:
        return name  # 单 token / 解析不出姓,原样保留(如纯 CJK)
    out = last
    if jr:
        out += ", " + jr
    if first:
        out += ", " + first
    return out


_VENUE_RE = re.compile(r"(?i)[,{]\s*(journal|booktitle)\s*=")


def has_venue(bibtex: str) -> bool:
    """BibTeX 是否已有 journal/booktitle(venue)字段。"""
    return bool(_VENUE_RE.search(bibtex))


def inject_journal(bibtex: str, venue: str) -> str:
    """给缺 venue 的条目补上 journal={venue}(已有则不动)。"""
    if not venue or has_venue(bibtex):
        return bibtex
    idx = bibtex.rfind("}")
    if idx == -1:
        return bibtex
    head = bibtex[:idx].rstrip().rstrip(",")
    return f"{head}, journal={{{venue}}} {bibtex[idx:]}"


def normalize_authors(field: str) -> str:
    """把作者字段(以 ' and ' 分隔)里每个名字统一成 `姓, 名`。"""
    parts = re.split(r"\s+and\s+", field.strip())
    return " and ".join(_format_name(p) for p in parts if p.strip())


def make_citekey(entry: dict) -> str:
    """生成统一的引用键 lastnameYYYYword(全小写),失败则回退原 ID。"""
    authors = entry.get("author", "")
    first_author = re.split(r"\s+and\s+", authors)[0] if authors else ""
    surname = ""
    if first_author:
        try:
            p = splitname(first_author)
            tokens = p.get("last", []) or p.get("von", [])
            surname = re.sub(r"[^a-z]", "", fold_text("".join(tokens)))
        except Exception:
            surname = ""
    year = re.sub(r"[^0-9]", "", entry.get("year", ""))[:4]
    words = re.findall(r"[A-Za-z]+", entry.get("title", "").lower())
    word = next((w for w in words if w not in _STOPWORDS and len(w) > 1), "")
    key = f"{surname}{year}{word}"
    return key if surname and year else entry.get("ID", key) or entry.get("ID", "")


def _new_parser() -> BibTexParser:
    parser = BibTexParser(common_strings=True)
    parser.ignore_nonstandard_types = False
    # 不解析字符串宏:doi.org 的 BibTeX 用裸 month=July,解析宏会抛 UndefinedString
    parser.interpolate_strings = False
    return parser


def _new_writer() -> BibTexWriter:
    writer = BibTexWriter()
    writer.indent = "  "
    writer.order_entries_by = None
    writer.display_order = _DISPLAY_ORDER
    return writer


def _split_names(field: str) -> list:
    """按 and 切分作者;花括号里的 and 不算({Centers for Disease Control and Prevention})。"""
    names, depth, start, i = [], 0, 0, 0
    while i < len(field):
        ch = field[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth = max(0, depth - 1)
        elif depth == 0 and ch.isspace():
            m = re.match(r"\s+and\s+", field[i:])
            if m:
                names.append(field[start:i])
                i += m.end()
                start = i
                continue
        i += 1
    names.append(field[start:])
    return names


def _clean_authors(field: str) -> str:
    """作者:每个名字统一成 `姓, 名` 并转成 LaTeX 写法;整体加花括号的机构作者原样保留。"""
    names = []
    field = re.sub(r"^(?:and\s+)+|(?:\s+and)+$", "", html.unescape(field).strip())   # 空名字留下的 and
    for name in _split_names(field):
        name = name.strip()
        if not name:
            continue
        if name.startswith("{") and name.endswith("}") and name.count("{") == 1:
            names.append("{" + to_latex(name[1:-1]) + "}")
        else:
            names.append(to_latex(_format_name(_decode(name))))
    return " and ".join(names)


def _house_style(entry: dict, title_override: Optional[str]) -> dict:
    out = {"ENTRYTYPE": entry.get("ENTRYTYPE", "misc"), "ID": entry.get("ID", "")}
    src = {k: v for k, v in entry.items() if isinstance(v, str)}
    if not src.get("publisher") and src.get("organization"):
        src["publisher"] = src["organization"]

    title = title_override if title_override else src.get("title", "")
    title = to_latex(title).strip()
    if title.endswith(".") and not title.endswith("..."):
        title = title[:-1]
    if title:
        out["title"] = protect_title_caps(title)

    for key in ("author", "editor"):
        if src.get(key):
            out[key] = _clean_authors(src[key])
    for key in _TEXT_FIELDS:
        if src.get(key):
            val = to_latex(src[key]).strip()
            out[key] = titlecase_venue(val) if key in _VENUE_FIELDS else val
    for key in ("edition", "year", "volume", "number", "doi"):
        if src.get(key):
            out[key] = src[key].strip()
    if src.get("pages"):
        out["pages"] = re.sub(r"\s*(?:[-–—]+)\s*", "--", _decode(src["pages"]).strip())
    return out


def normalize_bibtex(raw: str, title_override: Optional[str] = None) -> str:
    """解析后按本工具的统一格式输出(设计文档 §6)。

    固定字段集合与顺序、`姓, 名` 作者、统一引用键、LaTeX 变音写法、
    期刊/会议名实词首字母大写、页码 `--`、标题缩写加花括号保护。
    title_override:采用输入行的标题写法(仅在调用方确认是同一标题时传入)。
    解析失败原样返回。幂等。
    """
    try:
        db = bibtexparser.loads(raw, parser=_new_parser())
        if not db.entries:
            return raw
        db.entries = [_house_style(e, title_override) for e in db.entries]
        for entry in db.entries:
            entry["ID"] = make_citekey(entry)
        return bibtexparser.dumps(db, writer=_new_writer()).strip()
    except Exception:
        return raw


def set_field(bibtex: str, name: str, value: str, overwrite: bool = True) -> str:
    """设置(或覆盖)第一条条目的一个字段;解析失败原样返回。"""
    try:
        db = bibtexparser.loads(bibtex, parser=_new_parser())
        if not db.entries:
            return bibtex
        entry = db.entries[0]
        if not overwrite and entry.get(name):
            return bibtex
        entry[name] = str(value)
        return bibtexparser.dumps(db, writer=_new_writer()).strip()
    except Exception:
        return bibtex
