#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fetch_cec.py — 中电联官网（cec.org.cn）公文材料采集与入库脚本（零第三方依赖）。

功能：
1. 从中电联官网 CMS 接口（https://cec.org.cn/ms-mcms/mcms）分页采集通知公告、
   领导讲话/致辞、年度工作报告、行业供需/调研报告、重要会议通稿等真实公文材料；
2. 清洗 HTML 为规范 Markdown，自动过滤纯图片扫描件、视频外链与过短内容；
3. 按文种分目录落盘至 references/sources/cec/<category>/，增量去重（按 articleID）；
4. 自动生成 references/sources/cec/_manifest.json 与 references/sources/cec/INDEX.md；
5. 自动从已入库材料提炼结构化知识条目至 references/corpus/cec-reference.md，
   使 scripts/search_corpus.py 与 SKILL.md 工作流自动调用。

用法：
    python scripts/fetch_cec.py                    # 默认采集各核心栏目并更新索引与蒸馏层
    python scripts/fetch_cec.py --limit 15         # 每个分类最多新采 15 篇
    python scripts/fetch_cec.py --rebuild-only     # 仅基于本地已采文件重建索引与蒸馏层
    python scripts/fetch_cec.py --stats            # 查看本地中电联材料库统计
"""

import argparse
import html
import json
import re
import subprocess
import sys
import time
from collections import Counter, OrderedDict
from datetime import datetime, timezone, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
CEC_DIR = ROOT / "references" / "sources" / "cec"
MANIFEST_PATH = CEC_DIR / "_manifest.json"
INDEX_PATH = CEC_DIR / "INDEX.md"
CORPUS_CEC_PATH = ROOT / "references" / "corpus" / "cec-reference.md"

API_BASE = "https://cec.org.cn/ms-mcms/mcms"
DETAIL_URL_FMT = "https://www.cec.org.cn/detail/index.html?3-{aid}"
TZ_CN = timezone(timedelta(hours=8))

# 采集目标栏目配置：(栏目ID, 栏目名, 默认归类提示, 最大翻页数, 仅采匹配关键词)
SOURCES = [
    # 通知公告（核心）
    (168, "通知公告", "notice", 4, False),
    (236, "低碳环保·通知公告", "notice", 2, False),
    (249, "人才测评·通知公告", "notice", 2, False),
    (559, "规划改革·通知公告", "notice", 1, False),
    (602, "工作信息", "notice", 1, False),
    # 年度工作报告（核心）
    (565, "工作报告", "report", 1, False),
    # 领导致辞与重大论坛专题（核心）
    (894, "亚太电协大会·领导致辞", "speech", 1, False),
    (884, "2026崇礼论坛·要闻", "meeting", 2, False),
    (852, "2025崇礼论坛·要闻", "meeting", 2, False),
    (819, "2024崇礼论坛·要闻", "meeting", 2, False),
    (838, "第二届电力行业科技创新大会·要闻", "meeting", 1, False),
    # 本部动态（大页扫描，精准筛选领导讲话/致辞/典型发言/年度报告）
    (495, "本部动态", "auto", 26, True),
    # 行业供需报告与调研报告
    (826, "供需报告", "report", 2, False),
    (560, "调研报告", "report", 2, False),
    (472, "研究成果", "report", 1, False),
]

CATEGORY_META = OrderedDict([
    ("notice", ("通知公告与制度文件", "通知/公告/管理办法/征求意见/工作计划")),
    ("speech", ("领导讲话与会议致辞", "理事长/常务副理事长/秘书长致辞、主旨演讲、会议讲话")),
    ("report", ("工作报告与行业报告", "中电联年度工作报告、电力供需形势分析预测报告、调研报告")),
    ("meeting", ("重要会议与工作动态", "理事会、年会、工作会议、座谈会、总结会等政务通稿")),
])

# 标题分类关键词
SPEECH_KWS = ("讲话", "致辞", "主旨演讲", "主旨报告", "主题演讲", "演讲", "发言", "贺词", "寄语", "署名文章")
SPEECH_EXCLUDE_KWS = ("学习贯彻", "传达学习", "专题学习", "收听收看", "集中学习", "第一议题", "演讲比赛")
NOTICE_KWS = ("通知", "公告", "函", "管理办法", "实施细则", "工作计划", "征集", "征求意见", "评审结果", "名单", "准则")
REPORT_KWS = ("工作报告", "供需形势", "发展报告", "评价报告", "分析预测", "调研报告", "研究报告", "白皮书", "纲要", "规划")
MEETING_KWS = ("理事会", "会员代表大会", "年会", "工作会议", "总结会", "座谈会", "推进会", "启动会", "第一议题", "党委召开")

# 本部动态过滤关键词（仅保留公文/讲话/重要会议相关）
AUTO_KEEP_KWS = SPEECH_KWS + NOTICE_KWS + REPORT_KWS + MEETING_KWS


class HtmlToMarkdown(HTMLParser):
    """将中电联 CMS 的 HTML 正文清洗为干净的 Markdown 文本。"""

    BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "blockquote", "section"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.links: List[Tuple[str, str]] = []
        self._in_skip = 0
        self._in_a = False
        self._a_href = ""
        self._a_text: List[str] = []
        self._img_count = 0

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = dict(attrs)
        if tag in ("script", "style", "noscript"):
            self._in_skip += 1
            return
        if self._in_skip:
            return
        if tag == "img":
            self._img_count += 1
        elif tag == "br":
            self.parts.append("\n")
        elif tag in self.BLOCK_TAGS:
            self.parts.append("\n")
        elif tag == "td" or tag == "th":
            self.parts.append(" | ")
        elif tag == "a":
            href = (attr_map.get("href") or "").strip()
            if href and not href.startswith("javascript:"):
                self._in_a = True
                self._a_href = href
                self._a_text = []

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style", "noscript"):
            self._in_skip = max(0, self._in_skip - 1)
            return
        if self._in_skip:
            return
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")
        elif tag == "a" and self._in_a:
            txt = "".join(self._a_text).strip()
            if txt and self._a_href:
                if any(ext in self._a_href.lower() for ext in (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".rar")):
                    self.links.append((txt, self._a_href))
            self._in_a = False
            self._a_href = ""
            self._a_text = []

    def handle_data(self, data):
        if self._in_skip:
            return
        self.parts.append(data)
        if self._in_a:
            self._a_text.append(data)

    def get_result(self) -> Tuple[str, List[Tuple[str, str]], int]:
        raw = "".join(self.parts)
        raw = html.unescape(raw)
        raw = raw.replace("\u00a0", " ").replace("\u3000", " ").replace("\r\n", "\n").replace("\r", "\n")
        lines = []
        for line in raw.splitlines():
            s = re.sub(r"[ \t]+", " ", line).strip()
            # 去掉表格首尾多余分隔符
            s = re.sub(r"^\|+\s*", "", s)
            s = re.sub(r"\s*\|+$", "", s)
            if s:
                lines.append(s)
        text = "\n\n".join(lines)
        return text, self.links, self._img_count


def http_get_json(url: str, timeout: int = 15, retries: int = 2) -> Optional[dict]:
    """使用 curl.exe 请求 JSON（兼容 Windows 代理与 TLS 环境）。"""
    for attempt in range(retries + 1):
        try:
            proc = subprocess.run(
                [
                    "curl.exe",
                    "-sL",
                    "--connect-timeout",
                    str(timeout),
                    "--max-time",
                    str(timeout + 10),
                    "-H",
                    "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    "-H",
                    "Referer: https://www.cec.org.cn/",
                    url,
                ],
                capture_output=True,
                timeout=timeout + 15,
            )
            if proc.returncode == 0 and proc.stdout:
                return json.loads(proc.stdout.decode("utf-8", errors="ignore"))
        except Exception:
            pass
        if attempt < retries:
            time.sleep(0.8 * (attempt + 1))
    return None


def ts_to_date(ts) -> str:
    if not ts:
        return "0000-00-00"
    try:
        val = int(ts)
        if val > 10**11:
            val //= 1000
        return datetime.fromtimestamp(val, tz=TZ_CN).strftime("%Y-%m-%d")
    except Exception:
        return "0000-00-00"


def classify_doc(title: str, body: str, hint: str) -> str:
    """根据标题、正文特征与来源栏目提示判定文种分类。"""
    t = title.strip()
    if hint == "speech":
        return "speech"
    if any(k in t for k in SPEECH_KWS) and not any(ex in t for ex in SPEECH_EXCLUDE_KWS):
        return "speech"
    if any(k in t for k in ("通知", "公告", "管理办法", "实施细则", "征集", "征求意见", "准则", "工作计划")):
        return "notice"
    if any(k in t for k in ("工作报告", "供需形势", "发展报告", "评价报告", "调研报告", "研究报告", "白皮书", "纲要")):
        return "report"
    if hint in ("notice", "report", "meeting"):
        return hint
    if any(k in t for k in MEETING_KWS):
        return "meeting"
    return "meeting"


def safe_filename(date_str: str, aid: int, title: str) -> str:
    clean = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", title).strip()
    clean = re.sub(r"\s+", "_", clean)
    if len(clean) > 48:
        clean = clean[:48].rstrip("_")
    return f"{date_str}_{aid}_{clean}.md"


def extract_doc_number(text: str) -> str:
    m = re.search(r"([中电联\u4e00-\u9fff]{2,12}〔\d{4}〕\d+号|20\d{2}年第\d+号)", text[:400])
    return m.group(1) if m else ""


def extract_headings(body: str) -> List[str]:
    """提取公文中的一级/二级结构标题（一、二、三、等）。"""
    heads = []
    for line in body.splitlines():
        s = line.strip()
        if re.match(r"^[一二三四五六七八九十]+、.{2,40}$", s):
            heads.append(s)
        elif re.match(r"^（[一二三四五六七八九十]+）.{2,40}$", s) and len(heads) < 10:
            heads.append(s)
    return heads[:8]


def extract_key_sentences(body: str, limit: int = 3) -> List[str]:
    """抽取正文中有代表性的政策/工作/金句片段，供蒸馏层使用。"""
    candidates = []
    for para in body.split("\n\n"):
        p = para.strip()
        if len(p) < 35 or len(p) > 260:
            continue
        if any(skip in p for skip in ("联系人", "联系电话", "电子邮箱", "传真", "附件：", "邮政编码", "地址：")):
            continue
        score = 0
        for kw in ("新型电力系统", "绿色低碳", "高质量发展", "全国统一电力市场", "电力保供", "科技创新",
                   "标准化", "数智化", "能源安全", "双碳", "现将", "决定", "要求", "强调", "指出", "提出"):
            if kw in p:
                score += 1
        if score > 0:
            candidates.append((score, len(p), p))
    candidates.sort(key=lambda x: (-x[0], x[1]))
    res = [c[2] for c in candidates[:limit]]
    if not res:
        for para in body.split("\n\n"):
            p = para.strip()
            if 35 <= len(p) <= 240:
                res.append(p)
                if len(res) >= 2:
                    break
    return res


def load_manifest() -> Dict[int, dict]:
    if not MANIFEST_PATH.exists():
        return {}
    try:
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        return {int(item["article_id"]): item for item in data.get("items", [])}
    except Exception:
        return {}


def save_manifest(items_by_id: Dict[int, dict]) -> None:
    CEC_DIR.mkdir(parents=True, exist_ok=True)
    items = sorted(
        items_by_id.values(),
        key=lambda x: (x.get("publish_date", ""), -int(x.get("article_id", 0))),
        reverse=True,
    )
    by_cat = Counter(x["category"] for x in items)
    payload = {
        "source": "中国电力企业联合会官网 (https://www.cec.org.cn)",
        "updated_at": datetime.now(tz=TZ_CN).strftime("%Y-%m-%d %H:%M:%S"),
        "total": len(items),
        "by_category": {k: by_cat.get(k, 0) for k in CATEGORY_META},
        "items": items,
    }
    MANIFEST_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_article_md(meta: dict, body: str, links: List[Tuple[str, str]]) -> Path:
    cat_dir = CEC_DIR / meta["category"]
    cat_dir.mkdir(parents=True, exist_ok=True)
    fpath = cat_dir / meta["filename"]
    lines = [
        "---",
        f'title: "{meta["title"].replace(chr(34), chr(39))}"',
        f'article_id: {meta["article_id"]}',
        f'category: {meta["category"]}',
        f'category_cn: {CATEGORY_META[meta["category"]][0]}',
        f'source_column: "{meta["source_column"]}"',
        f'source_org: "{meta["source_org"]}"',
        f'publish_date: "{meta["publish_date"]}"',
        f'doc_number: "{meta.get("doc_number", "")}"',
        f'url: "{meta["url"]}"',
        f'chars: {meta["chars"]}',
        "---",
        "",
        f'# {meta["title"]}',
        "",
        f'> 来源：{meta["source_org"] or "中国电力企业联合会"}｜栏目：{meta["source_column"]}｜发布日期：{meta["publish_date"]}｜原文：{meta["url"]}',
        "",
        body,
    ]
    if links:
        lines.append("")
        lines.append("## 附件链接")
        lines.append("")
        for txt, href in links:
            lines.append(f"- [{txt}]({href})")
    fpath.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return fpath


def build_index_md(items_by_id: Dict[int, dict]) -> None:
    items = sorted(
        items_by_id.values(),
        key=lambda x: (x.get("publish_date", ""), int(x.get("article_id", 0))),
        reverse=True,
    )
    by_cat: Dict[str, List[dict]] = {k: [] for k in CATEGORY_META}
    for it in items:
        by_cat.setdefault(it["category"], []).append(it)

    out = [
        "# 中电联官网公文参考材料库索引",
        "",
        f"> 自动生成（`python scripts/fetch_cec.py`）；共收录 **{len(items)} 篇** 文字版公文与政务材料，全部源自中国电力企业联合会官网（cec.org.cn）。",
        "> 检索命令：`python scripts/search_corpus.py \"关键词\" --cec`（检索本原文库）或 `python scripts/search_corpus.py \"关键词\" --layer cec`（检索蒸馏提法层）。",
        "",
        "## 分类总览",
        "",
        "| 分类目录 | 类别名称 | 覆盖内容 | 篇数 |",
        "|----------|----------|----------|------|",
    ]
    for cat, (cn, desc) in CATEGORY_META.items():
        out.append(f"| `{cat}/` | {cn} | {desc} | {len(by_cat.get(cat, []))} |")

    for cat, (cn, _) in CATEGORY_META.items():
        grp = by_cat.get(cat, [])
        out.append("")
        out.append(f"## {cn}（{len(grp)} 篇）")
        out.append("")
        for it in grp:
            rel = f"{cat}/{it['filename']}"
            dn = f"｜{it['doc_number']}" if it.get("doc_number") else ""
            src = f"｜{it['source_org']}" if it.get("source_org") else ""
            out.append(f"- [{it['publish_date']}] [{it['title']}]({rel})（{it['chars']}字{dn}{src}）")

    INDEX_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


def build_corpus_layer(items_by_id: Dict[int, dict]) -> int:
    """从 references/sources/cec/ 提炼结构化知识条目至 references/corpus/cec-reference.md。

    条目严格遵守 references/corpus/*.md 的 `- **标题**：正文` 格式，
    以便 scripts/search_corpus.py 自动纳入 TF-IDF 排序检索。
    """
    items = sorted(
        items_by_id.values(),
        key=lambda x: (x.get("publish_date", ""), int(x.get("article_id", 0))),
        reverse=True,
    )
    by_cat: Dict[str, List[dict]] = {k: [] for k in CATEGORY_META}
    for it in items:
        by_cat.setdefault(it["category"], []).append(it)

    out = [
        "# 中电联公文参考材料层（电力行业通知 / 领导讲话 / 工作报告 / 行业动态）",
        "",
        "> 本文件由 `scripts/fetch_cec.py` 自动从 `references/sources/cec/` 提炼生成，供「超级公文写作 Skill」在起草电力行业与中电联相关公文时自动检索调用。",
        f"> 收录范围：中国电力企业联合会官网（cec.org.cn）真实文字版公文与政务材料共 {len(items)} 篇（通知公告 {len(by_cat['notice'])} 篇、领导讲话与致辞 {len(by_cat['speech'])} 篇、工作报告与行业报告 {len(by_cat['report'])} 篇、重要会议与工作动态 {len(by_cat['meeting'])} 篇）。",
        "> 用法：起草电力行业或中电联公文前，运行 `python scripts/search_corpus.py \"关键词\" --layer cec` 获取提法与骨架，再运行 `python scripts/search_corpus.py \"关键词\" --cec` 或直接查阅 `references/sources/cec/` 对应原文范本。",
        "",
    ]

    entry_count = 0
    for cat, (cn, desc) in CATEGORY_META.items():
        grp = by_cat.get(cat, [])
        if not grp:
            continue
        out.append(f"## {cn}（{len(grp)} 篇）")
        out.append("")
        out.append(f"覆盖：{desc}。")
        out.append("")
        for it in grp:
            rel_path = f"references/sources/cec/{cat}/{it['filename']}"
            fpath = CEC_DIR / cat / it["filename"]
            if not fpath.exists():
                continue
            raw = fpath.read_text(encoding="utf-8")
            # 去掉 frontmatter 和 H1/引用行
            parts = raw.split("---\n", 2)
            content = parts[2] if len(parts) >= 3 else raw
            body_lines = [l for l in content.splitlines() if not l.startswith("# ") and not l.startswith("> ")]
            body = "\n".join(body_lines).strip()

            heads = extract_headings(body)
            snippets = extract_key_sentences(body, limit=2)
            summary_bits = []
            if it.get("doc_number"):
                summary_bits.append(f"文号/编号：{it['doc_number']}")
            if it.get("source_org"):
                summary_bits.append(f"发文/来源：{it['source_org']}")
            summary_bits.append(f"日期：{it['publish_date']}")
            if heads:
                summary_bits.append("结构骨架：" + " / ".join(heads[:6]))
            if snippets:
                joined = " ".join(s.replace("\n", " ") for s in snippets)
                if len(joined) > 260:
                    joined = joined[:257] + "…"
                summary_bits.append("核心表述：" + joined)
            summary_bits.append(f"原文：`{rel_path}`")

            tag = f"中电联{cn[:4]}·{it['title']}"
            out.append(f"- **{tag}**：{'；'.join(summary_bits)}。→ {cn}（cec.org.cn·{it['publish_date']}）")
            entry_count += 1
        out.append("")

    CORPUS_CEC_PATH.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    return entry_count


def collect(limit_per_cat: int, min_chars: int, delay: float) -> Tuple[int, int, int]:
    items_by_id = load_manifest()
    # 校验已有文件是否仍在磁盘，移除已删除记录
    for aid in list(items_by_id.keys()):
        it = items_by_id[aid]
        if not (CEC_DIR / it["category"] / it["filename"]).exists():
            del items_by_id[aid]

    cat_added = Counter()
    existing_by_cat = Counter(it["category"] for it in items_by_id.values())
    seen_ids = set(items_by_id.keys())
    skipped_short = 0
    failed = 0

    for cid, col_name, hint, max_pages, filter_mode in SOURCES:
        # 若该默认分类已达到上限（auto 模式除外）则跳过
        if hint in CATEGORY_META and (existing_by_cat[hint] + cat_added[hint]) >= limit_per_cat:
            continue

        print(f"[采集] 栏目 {cid} ({col_name}) ...")
        for page in range(1, max_pages + 1):
            if hint in CATEGORY_META and (existing_by_cat[hint] + cat_added[hint]) >= limit_per_cat:
                break
            page_size = 100 if filter_mode else 30
            url = f"{API_BASE}/content/list?id={cid}&pageNumber={page}&pageSize={page_size}"
            data = http_get_json(url)
            if not data or not data.get("success"):
                failed += 1
                break
            lst = (data.get("data") or {}).get("list") or []
            if not lst:
                break

            for row in lst:
                aid = row.get("articleID")
                if not aid:
                    continue
                aid = int(aid)
                if aid in seen_ids:
                    continue
                title = (row.get("basicTitle") or "").replace("^", "").strip()
                if not title:
                    continue
                # 跳过视频/外链/PDF纯附件条目（优先采可解析全文的图文/文字件）
                if row.get("linkUrl") or row.get("mvUrl"):
                    continue
                if filter_mode and not any(k in title for k in AUTO_KEEP_KWS):
                    continue

                # 预判分类，已满则跳过，避免无谓请求详情页
                pre_cat = classify_doc(title, "", hint)
                if (existing_by_cat[pre_cat] + cat_added[pre_cat]) >= limit_per_cat:
                    continue

                detail = http_get_json(f"{API_BASE}/content/detail?id={aid}")
                if not detail or not detail.get("success") or not detail.get("data"):
                    failed += 1
                    continue
                dd = detail["data"]
                raw_html = dd.get("articleContent") or ""
                if not raw_html.strip():
                    skipped_short += 1
                    continue

                parser = HtmlToMarkdown()
                parser.feed(raw_html)
                body, links, img_count = parser.get_result()
                plain_len = len(re.sub(r"\s+", "", body))
                # 过滤纯图片扫描件或过短占位稿
                if plain_len < min_chars:
                    skipped_short += 1
                    continue

                cat = classify_doc(title, body, hint)
                if (existing_by_cat[cat] + cat_added[cat]) >= limit_per_cat:
                    continue

                pub_date = ts_to_date(dd.get("publicTime") or row.get("publicTime"))
                source_org = (dd.get("source") or "").strip()
                if source_org in ("-1", "null", "None"):
                    source_org = ""
                fname = safe_filename(pub_date, aid, title)
                meta = {
                    "article_id": aid,
                    "title": title,
                    "category": cat,
                    "source_column": dd.get("categoryName") or col_name,
                    "source_org": source_org,
                    "publish_date": pub_date,
                    "doc_number": extract_doc_number(title + "\n" + body),
                    "url": DETAIL_URL_FMT.format(aid=aid),
                    "filename": fname,
                    "chars": plain_len,
                    "img_count": img_count,
                    "attachments": len(links),
                }
                write_article_md(meta, body, links)
                items_by_id[aid] = meta
                seen_ids.add(aid)
                cat_added[cat] += 1
                print(f"  + [{cat}] {pub_date} {title[:42]} ({plain_len}字)")
                if delay > 0:
                    time.sleep(delay)

    save_manifest(items_by_id)
    build_index_md(items_by_id)
    corpus_n = build_corpus_layer(items_by_id)
    return sum(cat_added.values()), skipped_short, corpus_n


def print_stats() -> None:
    items_by_id = load_manifest()
    if not items_by_id:
        print("中电联参考材料库为空，请先运行：python scripts/fetch_cec.py")
        return
    by_cat = Counter(it["category"] for it in items_by_id.values())
    total_chars = sum(it.get("chars", 0) for it in items_by_id.values())
    print(f"中电联参考材料库：{len(items_by_id)} 篇 / 约 {total_chars / 10000:.1f} 万字")
    for cat, (cn, _) in CATEGORY_META.items():
        print(f"  {cat:8s} ({cn}): {by_cat.get(cat, 0):3d} 篇")


def main() -> int:
    parser = argparse.ArgumentParser(description="中电联官网公文材料采集与参考库构建")
    parser.add_argument("--limit", type=int, default=20, help="每个文种分类的目标上限篇数（默认 20）")
    parser.add_argument("--min-chars", type=int, default=180, help="最小纯文本字数，过滤扫描图片件（默认 180）")
    parser.add_argument("--delay", type=float, default=0.15, help="详情页请求间隔秒数（默认 0.15）")
    parser.add_argument("--rebuild-only", action="store_true", help="仅重建本地索引与蒸馏层，不联网采集")
    parser.add_argument("--stats", action="store_true", help="仅打印本地材料库统计")
    args = parser.parse_args()

    if args.stats:
        print_stats()
        return 0

    if args.rebuild_only:
        items_by_id = load_manifest()
        save_manifest(items_by_id)
        build_index_md(items_by_id)
        n = build_corpus_layer(items_by_id)
        print(f"[重建完成] 共 {len(items_by_id)} 篇原文，生成 {n} 条蒸馏检索条目。")
        return 0

    added, skipped, corpus_n = collect(args.limit, args.min_chars, args.delay)
    print(f"\n[采集完成] 新增 {added} 篇，跳过扫描件/过短 {skipped} 篇，蒸馏检索层共 {corpus_n} 条。")
    print_stats()
    return 0


if __name__ == "__main__":
    sys.exit(main())
