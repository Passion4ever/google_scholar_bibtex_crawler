# Google Scholar BibTeX Crawler

批量把参考文献转成**核对过的** BibTeX。直接贴整条参考文献就行,一行一条。

## 安装

```bash
pip install -r requirements.txt
```

## 用法

```bash
python -m scholar_bibtex <input.txt> [output.bib]
```

一条命令,三步,越往后越慢,所以只有前一步没解决的条目才进下一步:

1. **API**(约 1–2 分钟 / 60 条):用 OpenAlex / Crossref / DBLP / Semantic Scholar 找到论文,从 DOI 官方接口取 BibTeX。
2. **OpenReview**(每条几秒,对方限流时会等一会儿):行里引的是会议(ICLR、ICML、NeurIPS…)而 API 只找到预印本或没找到时,去 OpenReview 取会议的正式收录记录。不需要浏览器。只采纳同一个会议、同一届的主会记录:研讨会版本、被拒的投稿、别的会议的同名论文都不算。
3. **谷歌学术**(每条约 15 秒):剩下的条目。会打开一个独立的 Chromium 窗口,读搜索页前几条结果,挑标题、作者、年份都对得上的那一条。

每条结果都会拿**你输入那一行里自带的信息**(标题、第一作者、年份、是否预印本)核对,最后只有三种结局:

| 结局 | 含义 | 输出 |
|---|---|---|
| 采纳 | 全部核对通过 | BibTeX,带 `% Source: … \| Checked: …` |
| 存疑 | 多半是同一篇,但有一项对不上(最常见:只找到预印本版) | BibTeX,带 `% REVIEW: <哪项没过>`,请人工看一眼 |
| 失败 | 没找到同一篇 | 不输出条目,写入 `<output>.failed.txt`,重跑会再试 |

不会悄悄给你另一篇论文,也不会在你引用正式版时悄悄给预印本。

## 核对清单

跑完会生成 `<output>.report.txt`,把所有条目分成四类,**只有前三类需要你看**:

| 类别 | 含义 |
|---|---|
| 存疑 | 有内容对不上(标题、第一作者、年份、版本),需要你判断是不是同一篇;列出哪项没对上 |
| 失败 | 没找到对得上的结果 |
| 有出入 | 已采纳,但下列某项与你输入的不一样,逐项列出两边的值 |
| 一致 | 能对照的项目全部对上 |

"有出入"会比这些项目:

- **卷、期、页码**:认 `24(20), 2329–2338`、`2023, 14: 7370`(文章号)、`vol. 41, no. 2, pp. 423-443` 等写法;只写了起始页就只比起始页。
- **年份**:差一年时照常采纳,但会列出来。
- **作者**:第一作者是不是同一个人、来源里有而你没写的作者、你写了而来源里没有的作者(行里用"等 / et al."省略时不比名单)。
- **期刊 / 会议名**:容忍缩写(`J. Am. Chem. Soc.`、`PNAS`、`CVPR`),但 Nature 与 Nature Communications、ICML 与 ICLR 算不同。

"有出入"不代表谁错:可能是你的参考文献抄错了页码,也可能是来源的记录不全或写法不同,需要对照原文确认。这些出入同时以 `% NOTE` 写在 .bib 里对应条目的上方。行里只有标题时没有可对照的信息,清单里会注明"无从对照"。运行被中断时清单也会更新,并在开头注明。

常用开关:

- `--no-browser`:只跑前两步,不开浏览器。
- `--browser-only`:跳过 API,全部走谷歌学术(同样核对)。`python -m scholar_bibtex.scholar_browser` 等价于它。
- `--high` / `--low`:标题相似度阈值(默认 95 / 85);`--concurrency`;`--no-openalex` / `--no-semantic-scholar` / `--no-dblp` / `--no-openreview`。

## 输入格式

每行一条,`#` 开头为注释,重复的行只处理一次。支持:

```
# 整条参考文献(推荐:信息越全,核对越严)
Adaptive mixtures of local experts. Jacobs, Robert A., Jordan, Michael I. Neural Computation 3(1), 79–87, 1991.
Lespinet O, Labedan B. Orphan enzymes?[J]. Science, 2005, 307(5706): 42.

# 只有标题(只能核对标题)
De novo design of protein structure and function with RFdiffusion

# DOI,或 "标题 | DOI"(直接按 DOI 取,最权威)
10.1038/s41586-023-06415-8
```

行首的编号(`[12] `、`12. `)会自动忽略。除上面两种写法外,作者在前的 APA / IEEE / MLA / Vancouver 写法也能认出标题;实在认不出的行会整行拿去搜,且要求候选标题完整出现在行里、作者和年份都对得上才采纳。

## 输出的统一格式

各处给的 BibTeX 写法都不一样,本工具不管结果来自哪里都整理成同一种样子:

- **版本**以你输入那行引用的为准(正式版 / 预印本;年份差一年时照常采纳并加 `% NOTE`)。
- **字段**只留:title、author、journal / booktitle、year、volume、number、pages、publisher、doi(书籍另留 editor、edition、series;学位论文和报告另留 school、institution)。网址、月份等一律丢弃。
- **标题**用你输入里的写法(确认是同一标题时);缩写和驼峰词加花括号保护(`{SGD}`、`{ImageNet}`),免得参考文献样式把它们改成小写。
- **期刊 / 会议名**实词首字母大写(`Nucleic Acids Research`);常见缩写和固定写法会改对(`aaai` → `AAAI`、`neurips` → `NeurIPS`,`npj`、`eLife`、`bioRxiv` 保持原样)。用词取自来源,同一会议在不同来源的叫法可能不同。
- **作者** `姓, 名`;带重音的字母统一成 LaTeX 写法(`Doll{\'a}r`),希腊字母写成公式(`TGF-$\beta$`),原有的 `$…$` 公式不动;页码用 `--`;引用键 `姓+年+标题首个实词`。
- 年份优先用见刊年;没有页码的期刊用文章号。

## 续跑

重跑同一命令即可:采纳和存疑的条目跳过(注释保留),失败的重试。随时可以 Ctrl-C,已完成的不会丢。输出文件里不在本次输入中的旧条目会原样留在末尾。

**旧版本生成的 .bib 会被重新核对**:没有 `Checked:` 标记的旧条目先对着输入行离线核对一遍,通过的保留,不通过的重新获取。

## 配置

环境变量或项目根目录的 `.env`(环境变量优先;`.env` 已被 git 忽略):

```
CROSSREF_MAILTO=you@example.com     # 进入 Crossref 礼貌池,建议设置
OPENALEX_API_KEY=...                # 启用 OpenAlex(强烈建议:有它 API 阶段才快)
SEMANTIC_SCHOLAR_API_KEY=...        # 可选
```

某个数据源连续不可用(被限流、key 失效、防机器人验证页)时,本次运行会自动跳过它,并在结尾提示一次。

## 关于谷歌学术阶段

- **不碰你自己的浏览器**:用 Playwright 的独立 Chromium(找不到会自动下载,也可手动 `playwright install chromium`),配置目录独立。
- **验证码**:谷歌按 IP / 行为防爬,任何工具都绕不开。遇到时会响铃并弹系统通知,你在那个窗口里手动完成后**自动继续**(最多等 10 分钟,超时则结束本阶段,剩余条目留待重跑)。会话会保留,解一次后续会少很多。
- 减少验证码最有效的办法:别用被标记的 IP / 数据中心 IP,别太频繁地跑。

## License

MIT
