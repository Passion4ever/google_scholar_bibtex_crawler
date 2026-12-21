"""核对清单:把一次运行的结果整理成"人工需要看哪几条、看什么"。

工具的最终用途是核对参考文献。清单把条目分成四类 —— 存疑、失败、有出入、一致,
前三类才需要人看;"有出入"列出输入行与来源具体哪一项不一样(卷、期、页码、年份、作者、期刊名)。
"""
from dataclasses import dataclass, field
from typing import List

_SECTIONS = (
    ("review", "存疑", "有内容对不上,需要你判断是不是同一篇、同一版本(.bib 里标了 % REVIEW)"),
    ("failed", "失败", "没有找到对得上的结果;重跑同一命令会再试"),
    ("notes", "有出入", "已采纳,但下面这些地方与你的输入不一致,请对照原文确认哪边是对的"),
    ("ok", "一致", "能对照的项目全部对上"),
)


@dataclass
class Row:
    index: int                 # 输入文件里的第几条(去重、去注释后)
    query: str
    status: str                # review | failed | notes | ok
    key: str = ""              # 引用键
    details: List[str] = field(default_factory=list)
    unchecked: str = ""        # 没能对照的项目说明


def _short(text: str, n: int = 96) -> str:
    return text if len(text) <= n else text[:n] + "…"


def build_report(rows: List[Row], input_file: str, output_file: str, partial: bool = False) -> str:
    by = {key: [r for r in rows if r.status == key] for key, _, _ in _SECTIONS}
    counts = " | ".join(f"{label} {len(by[key])}" for key, label, _ in
                        (_SECTIONS[3], _SECTIONS[2], _SECTIONS[0], _SECTIONS[1]))
    out = [
        "参考文献核对清单",
        f"输入: {input_file}",
        f"输出: {output_file}",
        f"共 {len(rows)} 条:{counts}",
        *(["⚠️ 这次运行被中断了,下面只是中断时的状态;重跑同一命令会接着做。"] if partial else []),
        "",
        "每条都拿输入行里的标题、第一作者、年份、卷、期、页码、作者名单、期刊/会议名与来源逐项对照。",
        "序号是输入文件里的第几条(不计空行、注释和重复行);括号里是输出文件中的引用键。",
        "需要人工看的是前三类。",
    ]
    for key, label, hint in _SECTIONS:
        out += ["", f"== {label}({len(by[key])}):{hint} =="]
        for r in by[key]:
            head = f"[{r.index}] {_short(r.query)}"
            if r.key:
                head += f"  ({r.key})"
            out.append(head)
            out += [f"    · {d}" for d in r.details]
            if r.unchecked:
                out.append(f"    · {r.unchecked}")
        if not by[key]:
            out.append("(无)")
    return "\n".join(out) + "\n"
