from dataclasses import dataclass, field
from typing import List, Optional


@dataclass
class Candidate:
    """一个标题查询返回的候选论文。"""
    title: str
    doi: Optional[str] = None
    source: str = ""
    bibtex: Optional[str] = None  # 源若原生提供 BibTeX(如 DBLP/S2)
    year: Optional[int] = None
    type: Optional[str] = None    # journal-article / proceedings-article / posted-content ...
    url: Optional[str] = None     # DBLP 记录页 url(用于取官方 .bib)
    venue: Optional[str] = None   # 期刊/会议名(如 ICML、NeurIPS)


@dataclass
class Result:
    """一条输入的最终处理结果。"""
    query: str
    bibtex: Optional[str] = None
    doi: Optional[str] = None
    source: str = ""
    confidence: str = ""        # exact-doi | high | review | failed
    match_title: Optional[str] = None
    score: Optional[float] = None
    review: bool = False
    error: Optional[str] = None
    checked: str = ""           # 核对摘要,如 "title✓ author✓ year✓ version✓";DOI 精确取回为 "doi✓"
    notes: List[str] = field(default_factory=list)   # 写成 % NOTE 行
    stage: str = ""             # 结果来自哪一步:api | scholar | legacy

    @property
    def ok(self) -> bool:
        return self.bibtex is not None
