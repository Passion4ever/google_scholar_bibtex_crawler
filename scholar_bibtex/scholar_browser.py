"""基于 nodriver 的 Google Scholar BibTeX 抓取器(浏览器阶段)。

在统一流水线里它是第二阶段:只处理 API 拿不到"已核对结果"的条目。它会读搜索页
前几条结果,挑出标题(以及作者/年份)对得上的那一条再取 BibTeX,不再无条件取第一条。

为什么用 nodriver 而非 undetected-chromedriver:
- nodriver 通过 CDP 直连浏览器,不需要 ChromeDriver,**没有版本匹配问题**。
- 更隐身,新 IP 上验证码更少。

浏览器:优先用与系统隔离的独立 Chromium(Playwright 提供,不碰你的 Google
Chrome/Helium),没有则退回系统 Chrome。

注意:Google Scholar 的拦截是按 IP/行为来的,任何工具都躲不开已被标记的 IP。
遇到验证码时会弹系统通知+响铃,你在浏览器窗口里手动完成后脚本自动继续;
cookie/配置会持久化,解一次后续会少很多。

用法(等价于主命令加 --browser-only):
    python -m scholar_bibtex.scholar_browser <input.txt> [output.bib]
"""
import asyncio
import glob
import json
import os
import random
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import List, Optional
from urllib.parse import quote_plus

from .normalize import fold_text
from .refparse import Ref
from .verify import title_match

COOKIE_FILE = ".google_scholar_nodriver_cookies.dat"
# 固定的浏览器配置目录:保留 cookie/已过验证码的会话信任,后续验证码大幅减少
PROFILE_DIR = os.path.expanduser("~/.scholar_bibtex_chrome_profile")


async def _human_sleep(lo: float, hi: float):
    """随机化的"人类停顿",降低被识别为机器的概率。"""
    await asyncio.sleep(random.uniform(lo, hi))
RESULT_SELECTOR = ".gs_r.gs_or.gs_scl"
CITE_SELECTOR = "a.gs_or_cit"

# 拦截/验证码信号(出现在页面 URL 或正文)
_BLOCK_MARKERS = ("/sorry/", "unusual traffic", "not a robot", "recaptcha")


def find_isolated_chromium(bases=None) -> Optional[str]:
    """找 Playwright 装的独立 Chromium(与系统 Chrome/Helium 隔离),没有返回 None。

    通过 `pip install playwright && playwright install chromium` 获得。
    """
    if bases is None:
        bases = [
            os.path.expanduser("~/Library/Caches/ms-playwright"),  # macOS
            os.path.expanduser("~/.cache/ms-playwright"),          # Linux
        ]
        local = os.environ.get("LOCALAPPDATA")
        if local:
            bases.append(os.path.join(local, "ms-playwright"))     # Windows
    pats = [
        "chromium-*/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chromium-*/chrome-mac/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chromium-*/chrome-linux/chrome",
        "chromium-*/chrome-win/chrome.exe",                        # Windows
    ]
    matches = []
    for base in bases:
        if os.path.isdir(base):
            for pat in pats:
                matches.extend(glob.glob(os.path.join(base, pat)))
    if not matches:
        return None
    return sorted(matches)[-1]  # 版本号最大的


def ensure_isolated_chromium() -> Optional[str]:
    """确保有隔离 Chromium 可用:没有就用 Playwright 自动下载。返回路径或 None。

    让普通用户零配置:只要装了 playwright,首次自动下载隔离 Chromium,
    全程不碰系统 Chrome/Helium。
    """
    exe = find_isolated_chromium()
    if exe:
        return exe
    import importlib.util
    if importlib.util.find_spec("playwright") is None:
        return None  # 没装 playwright,交给调用方提示
    print("⬇️  首次运行:用 Playwright 下载隔离 Chromium(约 150MB,仅一次)…")
    try:
        subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"],
                       check=True)
    except Exception as e:
        print(f"   下载失败: {e}")
        return None
    return find_isolated_chromium()


async def _count_results(page) -> int:
    try:
        return await page.evaluate(
            f"document.querySelectorAll('{RESULT_SELECTOR}').length")
    except Exception:
        return 0


def looks_blocked(url: str, html: str) -> bool:
    """纯函数:由 URL/正文判断是否被拦截(便于单测)。"""
    if "/sorry/" in (url or "").lower():
        return True
    return any(m in (html or "").lower() for m in _BLOCK_MARKERS)


async def is_blocked(page) -> bool:
    """搜索页是否被拦截:有结果即未拦截;否则按 URL/正文特征判断。"""
    if await _count_results(page) > 0:
        return False
    try:
        url = await page.evaluate("location.href") or ""
    except Exception:
        url = ""
    try:
        html = await page.get_content() or ""
    except Exception:
        html = ""
    return looks_blocked(url, html)


def _notify(message: str):
    """跨平台提醒用户来过验证码:声音(可靠)+ 系统通知(尽力)+ 终端响铃。"""
    print("\a", end="", flush=True)  # 终端响铃(可能被终端静音)
    if sys.platform == "darwin":
        # macOS: afplay 播系统音(不需要通知权限,最可靠)+ 横幅通知(需权限,补充)
        try:
            subprocess.Popen(["afplay", "/System/Library/Sounds/Glass.aiff"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
        try:
            subprocess.Popen(
                ["osascript", "-e",
                 f'display notification "{message}" with title "Scholar BibTeX" '
                 f'sound name "Glass"'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            pass
    elif sys.platform == "win32":
        # Windows: winsound 响铃(标准库,无需权限)
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass
    else:
        # Linux: 尽力播个声音(有就响,没有就只剩终端响铃)
        for player, sound in [("paplay", "/usr/share/sounds/freedesktop/stereo/complete.oga"),
                              ("aplay", "/usr/share/sounds/alsa/Front_Center.wav")]:
            try:
                subprocess.Popen([player, sound],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                break
            except Exception:
                continue


async def wait_until_unblocked(is_blocked_fn, timeout: float, interval: float = 2.0) -> bool:
    """轮询直到页面不再被拦截。超时返回 False。"""
    deadline = time.monotonic() + timeout
    while True:
        if not await is_blocked_fn():
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(interval)


@dataclass
class GsOutcome:
    bibtex: Optional[str] = None
    picked_title: Optional[str] = None
    top_title: Optional[str] = None     # 搜索页第一条的标题(失败原因里用)
    error: Optional[str] = None
    aborted: bool = False               # 验证码超时等:调用方应停止浏览器阶段


_TITLE_MARK = re.compile(r"^(?:\[[^\]]{1,12}\]\s*)+")


def clean_result_title(text: str) -> str:
    """去掉搜索结果标题开头的 [PDF] [HTML] [BOOK] [CITATION] [引用] 等标记。"""
    return _TITLE_MARK.sub("", (text or "").strip()).strip()


def build_queries(ref: Ref) -> List[str]:
    """搜索词:先"标题 + 第一作者姓",再纯标题。"""
    title = ref.title or ref.raw
    queries = []
    if ref.first_surname:
        queries.append(f"{title} {ref.first_surname}")
    queries.append(title)
    return queries


def _result_title_ok(ref: Ref, shown: str, high: float) -> bool:
    shown = clean_result_title(shown)
    if not shown:
        return False
    if title_match(ref, shown, high)[0] >= high:
        return True
    # 谷歌学术会把很长的标题截断成"前半段 …":拿输入标题的同长度前缀比
    if shown.endswith(("…", "...")) and ref.title:
        head = shown.rstrip(".… ").strip()
        if len(head) >= 25:
            prefix = Ref(raw=ref.title[:len(head)], title=ref.title[:len(head)])
            return title_match(prefix, head, high)[0] >= high
    return False


def pick_result(ref: Ref, results: List[dict], high: float = 95.0) -> Optional[int]:
    """从搜索结果里挑第一条对得上的:标题达标,且(带上下文时)作者行里有该作者姓或年份。"""
    need_context = ref.has_context and bool(ref.first_surname or ref.years)
    surname = fold_text(ref.first_surname)
    years = {str(y + d) for y in ref.years for d in (-1, 0, 1)}
    for i, r in enumerate(results):
        if not _result_title_ok(ref, r.get("title", ""), high):
            continue
        if need_context:
            byline = fold_text(r.get("byline", ""))
            has_author = bool(surname) and surname in byline
            has_year = any(y in byline for y in years)
            if not (has_author or has_year):
                continue
        return i
    return None


_READ_RESULTS_JS = (
    "JSON.stringify(Array.from(document.querySelectorAll('%s')).slice(0, %d).map(function(r){"
    "var t=r.querySelector('.gs_rt'), a=r.querySelector('.gs_a');"
    "return {title: t ? t.innerText : '', byline: a ? a.innerText : ''};}))"
)


class ScholarFetcher:
    """谷歌学术抓取器。start() 之后对每条引用调 fetch(),最后 close()。"""

    CAPTCHA_TIMEOUT = 600.0   # 等人手动过验证码的最长时间(秒)
    TOP_N = 5

    def __init__(self):
        self.browser = None
        self._count = 0

    async def start(self) -> None:
        try:
            import nodriver
        except ImportError:
            raise RuntimeError("未安装 nodriver(pip install nodriver),无法使用谷歌学术阶段")
        # 优先用 Playwright 的独立 Chromium(隔离,不碰系统 Chrome/Helium),没有则自动下载
        start_kwargs = {"headless": False, "user_data_dir": PROFILE_DIR}
        exe = ensure_isolated_chromium()
        if exe:
            start_kwargs["browser_executable_path"] = exe
            print("🧩 浏览器: 独立 Chromium (Playwright,与系统浏览器隔离)")
        else:
            print("🧩 浏览器: 系统 Chrome 回退  (建议 pip install playwright 用隔离 Chromium)")
        self.browser = await nodriver.start(**start_kwargs)
        if os.path.exists(COOKIE_FILE):
            try:
                await self.browser.cookies.load(COOKIE_FILE)
            except Exception:
                pass

    async def close(self) -> None:
        if self.browser is None:
            return
        try:
            await self.browser.cookies.save(COOKIE_FILE)
        except Exception:
            pass
        try:
            self.browser.stop()
        except Exception:
            pass
        self.browser = None

    async def _open(self, url: str, lo: float, hi: float):
        """打开页面;被拦截则提醒并等人处理。返回页面,等待超时返回 None。"""
        page = await self.browser.get(url)
        await _human_sleep(lo, hi)
        if not await is_blocked(page):
            return page
        _notify("检测到验证码,请到浏览器窗口手动完成")
        print("\n" + "─" * 50)
        print("🤖 检测到 Google Scholar 验证码/拦截")
        print("   请在弹出的浏览器窗口里手动完成验证,完成后会自动继续")
        print(f"   (最多等 {int(self.CAPTCHA_TIMEOUT // 60)} 分钟;若窗口黑屏,点一下/拖动它即可重绘)")
        print("─" * 50)

        async def still_blocked():
            return await is_blocked(page)

        if not await wait_until_unblocked(still_blocked, self.CAPTCHA_TIMEOUT):
            return None
        print("   ✅ 验证通过,继续")
        try:
            await self.browser.cookies.save(COOKIE_FILE)
        except Exception:
            pass
        await _human_sleep(lo, hi)
        return page

    async def _read_results(self, page) -> List[dict]:
        try:
            raw = await page.evaluate(_READ_RESULTS_JS % (RESULT_SELECTOR, self.TOP_N))
            data = json.loads(raw) if isinstance(raw, str) else []
        except Exception:
            return []
        return [{"title": clean_result_title(d.get("title", "")),
                 "byline": d.get("byline", "")} for d in data if isinstance(d, dict)]

    async def _bibtex_of(self, page, index: int) -> Optional[str]:
        """点第 index 条结果的"引用" → 取 BibTeX 文本。取不到返回 None。"""
        try:
            rows = await page.select_all(RESULT_SELECTOR, timeout=10)
            cite = await rows[index].query_selector(CITE_SELECTOR)
        except Exception:
            return None
        if not cite:
            return None
        await cite.click()
        await _human_sleep(1.5, 3.0)
        # 引用弹窗里的 BibTeX 链接(return_enclosing_element=False 取到 <a> 本身)
        try:
            bib_link = await page.find("BibTeX", best_match=True,
                                       return_enclosing_element=False, timeout=10)
        except Exception:
            return None
        # nodriver 的 Element 用 .attrs 读 HTML 属性(没有 get_attribute 方法)
        href = bib_link.attrs.get("href") if bib_link else None
        if not href:
            return None
        bib_page = await self._open(href, 1.5, 3.0)
        if bib_page is None:
            return None
        try:
            text = await bib_page.evaluate(
                "(document.querySelector('pre')||document.body).innerText")
        except Exception:
            return None
        text = (text or "").strip()
        return text if "@" in text else None

    async def fetch(self, ref: Ref, high: float = 95.0) -> GsOutcome:
        """搜索 → 挑对得上的那条 → 取 BibTeX。"""
        if self._count:
            await _human_sleep(4, 8)      # 条目之间的礼貌延迟,降低被识别/被封概率
        self._count += 1
        top_title = None
        for query in build_queries(ref):
            url = "https://scholar.google.com/scholar?q=" + quote_plus(query)
            page = await self._open(url, 2.5, 4.5)
            if page is None:
                return GsOutcome(aborted=True, error="验证码等待超时")
            results = await self._read_results(page)
            if results and top_title is None:
                top_title = results[0]["title"]
            idx = pick_result(ref, results, high)
            if idx is None:
                continue
            bib = await self._bibtex_of(page, idx)
            if bib:
                return GsOutcome(bibtex=bib, picked_title=results[idx]["title"],
                                 top_title=top_title)
            return GsOutcome(top_title=top_title, picked_title=results[idx]["title"],
                             error="找到了对应结果,但没能取到它的 BibTeX")
        if top_title:
            return GsOutcome(top_title=top_title,
                             error=f'谷歌学术前 {self.TOP_N} 条都对不上(第一条是 "{top_title}")')
        return GsOutcome(error="谷歌学术没有返回结果")


def main(argv=None):
    """独立入口:等价于主命令加 --browser-only。"""
    from .cli import main as cli_main
    args = list(sys.argv[1:] if argv is None else argv)
    cli_main(args + ["--browser-only"])


if __name__ == "__main__":
    main()
