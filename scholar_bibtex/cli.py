import argparse
import asyncio
import logging
import os
import sys

from .config import Config
from .orchestrate import run
from .sources import DefaultSources

logger = logging.getLogger(__name__)


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        prog="scholar_bibtex",
        description="批量把参考文献 / 标题 / DOI 转成核对过的 BibTeX"
                    "(先 API,不过关的再上谷歌学术)",
    )
    p.add_argument("input", help="输入文件,每行一条:整条参考文献、标题、DOI 或 `标题 | DOI`")
    p.add_argument("output", nargs="?", help="输出 .bib(默认 input.bib)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--no-browser", action="store_true",
                   help="只用 API,不开浏览器;拿不到核对结果的条目记为存疑/失败")
    g.add_argument("--browser-only", action="store_true",
                   help="跳过 API,全部走谷歌学术(同样核对)")
    p.add_argument("--proxy", "-p", help="代理 host:port")
    p.add_argument("--high", type=float, help="自动采纳的标题相似度阈值")
    p.add_argument("--low", type=float, help="标记存疑的下限阈值")
    p.add_argument("--concurrency", type=int, help="API 阶段的全局并发上限")
    p.add_argument("--no-openalex", action="store_true")
    p.add_argument("--no-semantic-scholar", action="store_true")
    p.add_argument("--no-dblp", action="store_true")
    return p.parse_args(argv)


async def run_batch(input_file: str, output_file: str, *, cfg: Config, sources,
                    on_progress=None, mode: str = "api", fetcher_factory=None,
                    on_stage=None) -> dict:
    """处理一个输入文件(`orchestrate.run` 的薄包装;默认只跑 API 阶段)。"""
    return await run(input_file, output_file, cfg=cfg, sources=sources, mode=mode,
                     fetcher_factory=fetcher_factory, on_progress=on_progress,
                     on_stage=on_stage)


def _progress_line(i, total, r) -> str:
    if not r.ok:
        icon, tag, why = "❌", "失败", r.error or ""
    elif r.review:
        icon, tag, why = "⚠️", "存疑", r.error or ""
    else:
        where = "谷歌学术" if r.stage == "scholar" else "API"
        icon, tag, why = "✅", f"采纳·{where}", ""
    q = r.query if len(r.query) <= 50 else r.query[:50] + "…"
    line = f"  [{i}/{total}] {icon} {tag:<8} {q}"
    if why:
        line += f"\n             ↳ {why[:90]}"
    return line


def main(argv=None):
    args = parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s")

    if not os.path.exists(args.input):
        print(f"❌ 输入文件不存在: {args.input}")
        sys.exit(1)
    output = args.output or os.path.splitext(args.input)[0] + ".bib"

    cfg = Config.from_env(
        proxy=args.proxy, high=args.high, low=args.low, concurrency=args.concurrency,
    )
    if args.no_openalex:
        cfg.use_openalex = False
    if args.no_semantic_scholar:
        cfg.use_semantic_scholar = False
    if args.no_dblp:
        cfg.use_dblp = False
    mode = "api" if args.no_browser else "browser" if args.browser_only else "auto"

    print("📚 Scholar BibTeX")
    print(f"📂 输入: {args.input}  →  📄 输出: {output}\n")

    try:
        stats = asyncio.run(run(
            args.input, output, cfg=cfg, sources=DefaultSources(), mode=mode,
            on_progress=lambda i, total, r: print(_progress_line(i, total, r), flush=True),
            on_stage=lambda text: print("\n" + text, flush=True)))
    except KeyboardInterrupt:
        print(f"\n⏸  已中断。已完成的条目都在 {output} 里,重跑同一命令会接着做。")
        sys.exit(130)

    print(f"\n🎉 完成! API 采纳 {stats['accepted_api']} | 谷歌学术采纳 {stats['accepted_scholar']} | "
          f"存疑 {len(stats['review'])} | 失败 {len(stats['failed'])} | "
          f"沿用已有 {stats['kept']}")
    if stats.get("orphans"):
        print(f"ℹ️  输出文件里另有 {stats['orphans']} 条不在本次输入里的旧条目,已原样保留在末尾。")
    for notice in stats["notices"]:
        print(f"ℹ️  {notice}")
    if stats["review"]:
        print(f"⚠️  存疑 {len(stats['review'])} 条,已写入输出并标 % REVIEW,请人工核对:")
        for q in stats["review"][:8]:
            print(f"   • {q[:80]}")
        if len(stats["review"]) > 8:
            print(f"   … 其余见输出文件(搜索 REVIEW)")
    if stats["failed"]:
        print(f"❌ 失败 {len(stats['failed'])} 条,见 {output}.failed.txt(重跑会重试)")


if __name__ == "__main__":
    main()
