import logging
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .models import Result

logger = logging.getLogger(__name__)

_QUERY = "% Query:"


@dataclass
class Block:
    """输出文件里的一块:一条输入及其结果。"""
    query: str
    comments: List[str] = field(default_factory=list)   # 块内以 % 开头的行(不含 % Query 行)
    bibtex: Optional[str] = None                        # 无 @ 实体为 None

    @property
    def is_checked(self) -> bool:
        """是否已按当前规则定过结果(采纳或存疑)。旧版本产物没有这些标记,续跑时要重新核对。"""
        return self.bibtex is not None and any(
            "Checked:" in c or c.startswith("% REVIEW") for c in self.comments)


def load_blocks(output_file: str) -> Dict[str, Block]:
    """解析已有输出为 {原始行: Block},保留每块的注释行。"""
    blocks: Dict[str, Block] = {}
    if not os.path.exists(output_file):
        return blocks
    try:
        with open(output_file, "r", encoding="utf-8") as f:
            content = f.read()
    except (IOError, OSError, UnicodeDecodeError) as e:
        logger.warning("读取进度文件失败: %s", e)
        return blocks

    current: Optional[Block] = None
    body: List[str] = []

    def flush():
        if current is not None:
            text = "\n".join(body).strip()
            current.bibtex = text if text.startswith("@") else None
            blocks[current.query] = current

    # 只按换行符切:splitlines() 还会在 U+2028、\x0c、\x85 处断开,把一条 % Query 行切碎
    for line in content.split("\n"):
        if line.startswith(_QUERY):
            flush()
            current = Block(query=line[len(_QUERY):].strip())
            body = []
        elif current is None:
            continue
        elif line.lstrip().startswith("%"):
            current.comments.append(line.strip())
        else:
            body.append(line)
    flush()
    return blocks


def load_done(output_file: str) -> Dict[str, str]:
    """返回 {query: bibtex},仅含取到 @ 内容的条目(失败/无内容的不计入,以便重试)。"""
    return {q: b.bibtex for q, b in load_blocks(output_file).items() if b.bibtex}


def format_block(block: Block) -> str:
    """把一块原样写回(末尾含空行)。"""
    lines = [f"{_QUERY} {block.query}"] + list(block.comments)
    if block.bibtex:
        lines.append(block.bibtex)
    return "\n".join(lines) + "\n\n"


def write_atomic(path: str, text: str) -> None:
    """先写临时文件再替换,中途被打断也不会留下半个文件。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def format_entry(result: Result) -> str:
    """把一条 Result 渲染为带溯源注释的 .bib 文本块(末尾含空行)。"""
    lines = [f"{_QUERY} {result.query}"]
    if result.ok and result.checked:
        # 统一流水线的结果:带核对摘要
        tail = f"Source: {result.source} | Checked: {result.checked}"
        if result.review:
            lines.append(f"% REVIEW: {result.error or '请人工核对'} | {tail}")
        else:
            lines.append(f"% {tail}")
        lines.extend(f"% NOTE: {n}" for n in result.notes)
        lines.append(result.bibtex)
    elif result.ok:
        # 未经核对步骤的结果(纯 API 管线的旧格式)
        if result.review:
            lines.append(
                f'% REVIEW: 匹配到 "{result.match_title}" '
                f"score={result.score:.0f} via {result.source} —— 请人工核对"
            )
            if result.error:   # 冲突说明(如同名不同篇的多个 DOI)
                lines.append(f"% NOTE: {result.error}")
        else:
            conf = result.confidence
            detail = f"% Source: {result.source} | Confidence: {conf}"
            if result.match_title and result.score is not None:
                detail += f' | Match: "{result.match_title}" score={result.score:.0f}'
            lines.append(detail)
        lines.append(result.bibtex)
    else:
        lines.append("% Failed")
        if result.error:
            lines.append(f"% Reason: {result.error}")
    return "\n".join(lines) + "\n\n"
