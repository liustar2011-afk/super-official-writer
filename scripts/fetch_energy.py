#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""fetch_energy.py — 能源电力权威官网公文材料多源采集器（零第三方依赖）。

覆盖来源：
1. 国家能源局（www.nea.gov.cn）：通知、公告、政策解读、新闻发布、局工作动态（含领导讲话）
2. 国家发展和改革委员会（www.ndrc.gov.cn）：通知公告中筛选发改能源/电力/电网/电价/新能源/储能/绿电类红头文件
3. 中国南方电网（www.csg.cn）：公司要闻（领导宣讲/致辞/重要会议）、企业公告

输出：
- 原文范本库：references/sources/energy/<site>/<category>/*.md
- 元数据清单：references/sources/energy/_manifest.json
- 分类总索引：references/sources/energy/INDEX.md
- 蒸馏检索层：references/corpus/energy-reference.md（自动接入 scripts/search_corpus.py）

用法：
    python scripts/fetch_energy.py                  # 默认采集三站并重建索引与蒸馏层
    python scripts/fetch_energy.py --limit 25       # 每站采集上限（默认 25）
    python scripts/fetch_energy.py --rebuild-only   # 仅基于本地重建索引与蒸馏层
    python scripts/fetch_energy.py --stats          # 查看本地能源电力扩展库统计
"""

import argparse
import hashlib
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
from urllib.parse import urljoin

ROOT = Path(__file__).resolve().parent.parent
ENERGY_DIR = ROOT / "references" / "sources" / "energy"
MANIFEST_PATH = ENERGY_DIR / "_manifest.json"
INDEX_PATH = ENERGY_DIR / "INDEX.md"
CORPUS_ENERGY_PATH = ROOT / "references" / "corpus" / "energy-reference.md"

TZ_CN = timezone(timedelta(hours=8))

SITE_META = OrderedDict([
    ("nea", ("国家能源局", "https://www.nea.gov.cn")),
    ("ndrc", ("国家发展和改革委员会", "https://www.ndrc.gov.cn")),
    ("csg", ("中国南方电网", "https://www.csg.cn")),
    ("sgcc", ("国家电网有限公司（国资委/中电联专题）", "http://www.sasac.gov.cn/n2588025/n2588124/index.html")),
])

CATEGORY_META = OrderedDict([
    ("notice", ("通知公告与政策文件", "红头通知/公告/管理办法/工作指引/复函/征求意见")),
    ("speech", ("领导讲话与新闻发布", "领导讲话/致辞/宣讲/答记者问/新闻发布会实录")),
    ("report", ("规划纲要与政策解读", "五年规划/政策解读/实施方案/专项报告")),
    ("meeting", ("重要会议与行业动态", "全国能源工作会议/推进协调会/央企工作动态")),
])

# 发改委通知页筛选能源电力相关文件的关键词
ENERGY_POWER_KWS = (
    "电力", "能源", "电网", "新能源", "储能", "煤电", "煤炭", "核电", "水电", "风电", "光伏",
    "电价", "绿电", "绿证", "虚拟电厂", "算电", "发改能源", "发改办能源", "电力市场", "油气",
    "天然气", "氢能", "抽水蓄能", "配电网", "充电", "零碳", "碳达峰", "碳中和",
)

# 国家能源局 datasource 列表：(ds_url, page_base_url, 栏目名, 默认分类, 最多取条数)
NEA_SOURCES = [
    ("https://www.nea.gov.cn/policy/ds_7290c82b05cc4d49be4971ade193edfc.json", "https://www.nea.gov.cn/policy/", "通知", "notice", 20),
    ("https://www.nea.gov.cn/policy/ds_6db2ed2a0ae946d882bcc769494c99be.json", "https://www.nea.gov.cn/policy/", "公告", "notice", 8),
    ("https://www.nea.gov.cn/policy/ds_694d98bc00ff4b8aa78ee2782c27acba.json", "https://www.nea.gov.cn/policy/", "政策解读", "report", 8),
    ("https://www.nea.gov.cn/xwfb/ds_4f3484af7ea244e7ab18d094856c82a6.json", "https://www.nea.gov.cn/xwfb/", "新闻发布", "speech", 8),
    ("https://www.nea.gov.cn/news/ds_c9f95ed9895045b9804bbed332636104.json", "https://www.nea.gov.cn/news/", "局工作动态", "auto", 10),
]


class HtmlToMarkdown(HTMLParser):
    BLOCK_TAGS = {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "blockquote", "section"}

    def __init__(self, base_url: str = ""):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.parts: List[str] = []
        self.links: List[Tuple[str, str]] = []
        self._in_skip = 0
        self._in_a = False
        self._a_href = ""
        self._a_text: List[str] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = dict(attrs)
        if tag in ("script", "style", "noscript", "iframe"):
            self._in_skip += 1
            return
        if self._in_skip:
            return
        if tag == "br" or tag in self.BLOCK_TAGS:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append(" | ")
        elif tag == "a":
            href = (attr_map.get("href") or "").strip()
            if href and not href.startswith("javascript:"):
                self._in_a = True
                self._a_href = urljoin(self.base_url, href) if self.base_url else href
                self._a_text = []

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style", "noscript", "iframe"):
            self._in_skip = max(0, self._in_skip - 1)
            return
        if self._in_skip:
            return
        if tag in self.BLOCK_TAGS:
            self.parts.append("\n")
        elif tag == "a" and self._in_a:
            txt = "".join(self._a_text).strip()
            if txt and self._a_href:
                if any(ext in self._a_href.lower() for ext in (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".zip", ".wps")):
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

    def get_result(self) -> Tuple[str, List[Tuple[str, str]]]:
        raw = html.unescape("".join(self.parts))
        raw = raw.replace("\u00a0", " ").replace("\u3000", " ").replace("\r\n", "\n").replace("\r", "\n")
        lines = []
        for line in raw.splitlines():
            s = re.sub(r"[ \t]+", " ", line).strip()
            s = re.sub(r"^\|+\s*", "", s)
            s = re.sub(r"\s*\|+$", "", s)
            if s and s not in ("扫一扫在手机打开当前页", "打印本页", "关闭窗口", "分享到："):
                lines.append(s)
        return "\n\n".join(lines), self.links


def http_get(url: str, timeout: int = 12, retries: int = 2) -> str:
    for attempt in range(retries + 1):
        try:
            proc = subprocess.run(
                [
                    "curl.exe", "-sL",
                    "--connect-timeout", str(timeout),
                    "--max-time", str(timeout + 8),
                    "-H", "User-Agent: Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                    url,
                ],
                capture_output=True,
                timeout=timeout + 12,
            )
            if proc.returncode == 0 and proc.stdout:
                return proc.stdout.decode("utf-8", errors="ignore")
        except Exception:
            pass
        if attempt < retries:
            time.sleep(0.6 * (attempt + 1))
    return ""


def extract_div_by_marker(page_html: str, patterns: List[str]) -> str:
    """按给定正则匹配正文容器起始标签，并用栈平衡提取完整内部 HTML。"""
    for pat in patterns:
        m = re.search(pat, page_html, re.I)
        if not m:
            continue
        start = m.end()
        tag_m = re.match(r"<(\w+)", m.group(0))
        tag = tag_m.group(1).lower() if tag_m else "div"
        depth = 1
        pos = start
        token_re = re.compile(rf"<(/?){tag}\b[^>]*>", re.I)
        for tm in token_re.finditer(page_html, start):
            if tm.group(1) == "/":
                depth -= 1
                if depth == 0:
                    return page_html[start:tm.start()]
            else:
                depth += 1
        # 回退：截断到下一个 footer 或 script
        return page_html[start:start + 40000]
    return ""


def extract_meta(page_html: str, name: str) -> str:
    m = re.search(rf'<meta[^>]+name=["\']{re.escape(name)}["\'][^>]+content=["\']([^"\']*)["\']', page_html, re.I)
    if not m:
        m = re.search(rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+name=["\']{re.escape(name)}["\']', page_html, re.I)
    return html.unescape(m.group(1)).strip() if m else ""


def extract_doc_number(text: str) -> str:
    m = re.search(
        r"((?:发改|国能|国办|电监)[\u4e00-\u9fff]{1,8}〔\d{4}〕\d+号|国家能源局公告\s*20\d{2}年第\d+号|20\d{2}年第\d+号)",
        text[:600],
    )
    return m.group(1) if m else ""


def extract_headings(body: str) -> List[str]:
    heads = []
    for line in body.splitlines():
        s = line.strip()
        if re.match(r"^[一二三四五六七八九十]+、.{2,42}$", s):
            heads.append(s)
        elif re.match(r"^（[一二三四五六七八九十]+）.{2,42}$", s) and len(heads) < 10:
            heads.append(s)
    return heads[:8]


def extract_key_sentences(body: str, limit: int = 2) -> List[str]:
    cands = []
    for para in body.split("\n\n"):
        p = para.strip()
        if len(p) < 35 or len(p) > 260:
            continue
        if any(sk in p for sk in ("联系人", "联系电话", "电子邮箱", "传真", "附件：", "邮政编码")):
            continue
        score = sum(
            1 for kw in (
                "新型电力系统", "新型能源体系", "全国统一电力市场", "电力保供", "绿色低碳",
                "高质量发展", "能源安全", "双碳", "十五五", "虚拟电厂", "新能源", "配电网",
                "通知如下", "印发", "强调", "指出", "要求", "部署",
            )
            if kw in p
        )
        if score > 0:
            cands.append((score, len(p), p))
    cands.sort(key=lambda x: (-x[0], x[1]))
    res = [c[2] for c in cands[:limit]]
    if not res:
        for para in body.split("\n\n"):
            p = para.strip()
            if 35 <= len(p) <= 240:
                res.append(p)
                if len(res) >= limit:
                    break
    return res


def classify_doc(title: str, hint: str) -> str:
    t = title.strip()
    if any(k in t for k in ("答记者问", "新闻发布会", "讲话", "致辞", "宣讲", "主旨演讲", "发言")):
        if "传达学习" not in t and "党组传达" not in t:
            return "speech"
    if any(k in t for k in ("通知", "公告", "复函", "管理办法", "工作指引", "规定", "严正声明", "公示")):
        return "notice"
    if any(k in t for k in ("解读", "规划", "纲要", "实施方案", "工作报告", "白皮书", "蓝皮书", "发展报告")):
        return "report"
    if hint in CATEGORY_META:
        return hint
    return "meeting"


def make_doc_id(site: str, url: str) -> str:
    h = hashlib.md5(url.encode("utf-8")).hexdigest()[:10]
    return f"{site}_{h}"


def safe_filename(date_str: str, doc_id: str, title: str) -> str:
    clean = re.sub(r'[\\/:*?"<>|\r\n\t]+', "", title).strip()
    clean = re.sub(r"\s+", "_", clean)
    if len(clean) > 46:
        clean = clean[:46].rstrip("_")
    return f"{date_str}_{doc_id}_{clean}.md"


def parse_date_from_text(s: str, url: str = "") -> str:
    m = re.search(r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.search(r"/(20\d{2})(\d{2})(\d{2})/", url)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    m = re.search(r"t(20\d{2})(\d{2})(\d{2})_", url)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return "0000-00-00"


def load_manifest() -> Dict[str, dict]:
    if not MANIFEST_PATH.exists():
        return {}
    try:
        data = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
        return {it["doc_id"]: it for it in data.get("items", [])}
    except Exception:
        return {}


def save_manifest(items_by_id: Dict[str, dict]) -> None:
    ENERGY_DIR.mkdir(parents=True, exist_ok=True)
    items = sorted(
        items_by_id.values(),
        key=lambda x: (x.get("publish_date", ""), x.get("doc_id", "")),
        reverse=True,
    )
    by_site = Counter(x["site"] for x in items)
    by_cat = Counter(x["category"] for x in items)
    payload = {
        "source": "能源电力权威官网多源公文参考库（国家能源局 / 国家发改委 / 中国南方电网 / 国家电网专题）",
        "updated_at": datetime.now(tz=TZ_CN).strftime("%Y-%m-%d %H:%M:%S"),
        "total": len(items),
        "by_site": {k: by_site.get(k, 0) for k in SITE_META},
        "by_category": {k: by_cat.get(k, 0) for k in CATEGORY_META},
        "items": items,
    }
    MANIFEST_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_doc_md(meta: dict, body: str, links: List[Tuple[str, str]]) -> Path:
    out_dir = ENERGY_DIR / meta["site"] / meta["category"]
    out_dir.mkdir(parents=True, exist_ok=True)
    fpath = out_dir / meta["filename"]
    lines = [
        "---",
        f'title: "{meta["title"].replace(chr(34), chr(39))}"',
        f'doc_id: "{meta["doc_id"]}"',
        f'site: "{meta["site"]}"',
        f'site_cn: "{SITE_META[meta["site"]][0]}"',
        f'category: "{meta["category"]}"',
        f'category_cn: "{CATEGORY_META[meta["category"]][0]}"',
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
        f'> 来源：{meta["source_org"] or SITE_META[meta["site"]][0]}｜栏目：{meta["source_column"]}｜发布日期：{meta["publish_date"]}｜原文：{meta["url"]}',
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


def collect_nea(items_by_id: Dict[str, dict], max_new: int, min_chars: int, delay: float) -> int:
    print("[采集] 国家能源局 (www.nea.gov.cn) ...")
    added = 0
    for ds_url, base_url, col_name, hint, col_max in NEA_SOURCES:
        if added >= max_new:
            break
        raw = http_get(ds_url)
        if not raw:
            continue
        try:
            rows = json.loads(raw).get("datasource") or []
        except Exception:
            continue
        col_got = 0
        for row in rows:
            if added >= max_new or col_got >= col_max:
                break
            pub_url = (row.get("publishUrl") or "").strip()
            if not pub_url:
                continue
            full_url = urljoin(base_url, pub_url)
            if "nea.gov.cn" not in full_url:
                continue
            doc_id = make_doc_id("nea", full_url)
            if doc_id in items_by_id:
                continue
            title = re.sub(r"<[^>]+>", "", row.get("showTitle") or "").strip()
            if not title:
                continue
            # 局工作动态优先保留领导讲话、会议、电力/能源部署
            if hint == "auto" and not any(
                k in title for k in ("讲话", "会议", "召开", "部署", "调研", "电力", "能源", "通知", "印发", "工作")
            ):
                continue

            page = http_get(full_url)
            if not page:
                continue
            content_html = extract_div_by_marker(
                page,
                [
                    r'<div[^>]+id=["\']detailContent["\'][^>]*>',
                    r'<div[^>]+class=["\'][^"\']*article-content[^"\']*["\'][^>]*>',
                    r'<div[^>]+id=["\']detail["\'][^>]*>',
                ],
            )
            if not content_html:
                continue
            parser = HtmlToMarkdown(full_url)
            parser.feed(content_html)
            body, links = parser.get_result()
            plain_len = len(re.sub(r"\s+", "", body))
            if plain_len < min_chars:
                continue

            pub_date = parse_date_from_text(str(row.get("publishTime") or "") + " " + extract_meta(page, "PubDate"), full_url)
            source_org = extract_meta(page, "ContentSource") or "国家能源局"
            cat = classify_doc(title, hint)
            fname = safe_filename(pub_date, doc_id, title)
            meta = {
                "doc_id": doc_id,
                "site": "nea",
                "title": title,
                "category": cat,
                "source_column": col_name,
                "source_org": source_org,
                "publish_date": pub_date,
                "doc_number": extract_doc_number(title + "\n" + body),
                "url": full_url,
                "filename": fname,
                "chars": plain_len,
                "attachments": len(links),
            }
            write_doc_md(meta, body, links)
            items_by_id[doc_id] = meta
            added += 1
            col_got += 1
            print(f"  + [nea/{cat}] {pub_date} {title[:44]} ({plain_len}字)")
            if delay > 0:
                time.sleep(delay)
    return added


def collect_ndrc(items_by_id: Dict[str, dict], max_new: int, min_chars: int, delay: float) -> int:
    print("[采集] 国家发展和改革委员会·能源电力专题 (www.ndrc.gov.cn) ...")
    added = 0
    base = "https://www.ndrc.gov.cn/xxgk/zcfb/tz/"
    a_re = re.compile(r'<a[^>]+href=["\']([^"\']+\.html)["\'][^>]*>(.*?)</a>', re.S | re.I)

    for page_idx in range(0, 8):
        if added >= max_new:
            break
        list_url = base if page_idx == 0 else f"{base}index_{page_idx}.html"
        h = http_get(list_url)
        if not h:
            break
        for href, raw_txt in a_re.findall(h):
            if added >= max_new:
                break
            title = html.unescape(re.sub(r"<[^>]+>|\s+", " ", raw_txt)).strip()
            if len(title) < 8 or "一图读懂" in title:
                continue
            if not any(k in title for k in ENERGY_POWER_KWS):
                continue
            full_url = urljoin(base, href)
            if "ndrc.gov.cn" not in full_url:
                continue
            doc_id = make_doc_id("ndrc", full_url)
            if doc_id in items_by_id:
                continue

            page = http_get(full_url)
            if not page:
                continue
            content_html = extract_div_by_marker(
                page,
                [
                    r'<div[^>]+class=["\'][^"\']*TRS_Editor[^"\']*["\'][^>]*>',
                    r'<div[^>]+class=["\'][^"\']*article_con[^"\']*["\'][^>]*>',
                ],
            )
            if not content_html:
                continue
            parser = HtmlToMarkdown(full_url)
            parser.feed(content_html)
            body, links = parser.get_result()
            plain_len = len(re.sub(r"\s+", "", body))
            if plain_len < min_chars:
                continue

            pub_date = parse_date_from_text(extract_meta(page, "PubDate"), full_url)
            source_org = extract_meta(page, "ContentSource") or "国家发展和改革委员会"
            col_name = "政策解读/答记者问" if "/jd/" in full_url else "通知公告"
            cat = classify_doc(title, "notice" if "/tz/" in full_url else "report")
            fname = safe_filename(pub_date, doc_id, title)
            meta = {
                "doc_id": doc_id,
                "site": "ndrc",
                "title": title,
                "category": cat,
                "source_column": col_name,
                "source_org": source_org,
                "publish_date": pub_date,
                "doc_number": extract_doc_number(title + "\n" + body),
                "url": full_url,
                "filename": fname,
                "chars": plain_len,
                "attachments": len(links),
            }
            write_doc_md(meta, body, links)
            items_by_id[doc_id] = meta
            added += 1
            print(f"  + [ndrc/{cat}] {pub_date} {title[:44]} ({plain_len}字)")
            if delay > 0:
                time.sleep(delay)
    return added


def collect_csg(items_by_id: Dict[str, dict], max_new: int, min_chars: int, delay: float) -> int:
    print("[采集] 中国南方电网 (www.csg.cn) ...")
    added = 0
    a_re = re.compile(r'<a[^>]+href=["\']([^"\']+t20\d{6}_\d+\.html)["\'][^>]*>(.*?)</a>', re.S | re.I)
    csg_cols = [
        ("https://www.csg.cn/xwzx/qygg/", "企业公告", "notice", 2),
        ("https://www.csg.cn/xwzx/2026/2026gsyw/", "公司要闻", "auto", 3),
    ]

    for base, col_name, hint, max_pages in csg_cols:
        for page_idx in range(0, max_pages):
            if added >= max_new:
                break
            list_url = base if page_idx == 0 else f"{base}index_{page_idx}.html"
            h = http_get(list_url)
            if not h:
                break
            for href, raw_txt in a_re.findall(h):
                if added >= max_new:
                    break
                title = html.unescape(re.sub(r"<[^>]+>|\s+", " ", raw_txt)).strip()
                if len(title) < 8:
                    continue
                if hint == "auto" and not any(
                    k in title for k in ("致辞", "宣讲", "讲话", "会议", "推进", "印发", "党组", "发布", "规划", "新型电力系统", "绿电")
                ):
                    continue
                full_url = urljoin(base, href)
                doc_id = make_doc_id("csg", full_url)
                if doc_id in items_by_id:
                    continue

                page = http_get(full_url)
                if not page:
                    continue
                content_html = extract_div_by_marker(
                    page,
                    [
                        r'<div[^>]+id=["\']ArtText["\'][^>]*>',
                        r'<div[^>]+id=["\']articleText["\'][^>]*>',
                        r'<div[^>]+class=["\'][^"\']*TRS_Editor[^"\']*["\'][^>]*>',
                        r'<div[^>]+class=["\'][^"\']*news_content[^"\']*["\'][^>]*>',
                    ],
                )
                if not content_html:
                    continue
                parser = HtmlToMarkdown(full_url)
                parser.feed(content_html)
                body, links = parser.get_result()
                plain_len = len(re.sub(r"\s+", "", body))
                if plain_len < min_chars:
                    continue

                pub_date = parse_date_from_text(extract_meta(page, "PubDate"), full_url)
                cat = classify_doc(title, hint)
                fname = safe_filename(pub_date, doc_id, title)
                meta = {
                    "doc_id": doc_id,
                    "site": "csg",
                    "title": title,
                    "category": cat,
                    "source_column": col_name,
                    "source_org": "中国南方电网有限责任公司",
                    "publish_date": pub_date,
                    "doc_number": extract_doc_number(title + "\n" + body),
                    "url": full_url,
                    "filename": fname,
                    "chars": plain_len,
                    "attachments": len(links),
                }
                write_doc_md(meta, body, links)
                items_by_id[doc_id] = meta
                added += 1
                print(f"  + [csg/{cat}] {pub_date} {title[:44]} ({plain_len}字)")
                if delay > 0:
                    time.sleep(delay)
    return added


def collect_sgcc(items_by_id: Dict[str, dict], max_new: int, min_chars: int, delay: float) -> int:
    """从国务院国资委官网（央企联播）与中电联官网（会员动态/行业要闻）合规采集国家电网专题材料。"""
    print("[采集] 国家电网专题（国资委官网 + 中电联会员动态） ...")
    added = 0
    sgcc_kws = ("国家电网", "国网")

    # 通道 1：国务院国资委官网·央企联播（sasac.gov.cn）
    sasac_base = "http://www.sasac.gov.cn/n2588025/n2588124/"
    first_html = http_get(sasac_base + "index.html")
    a_re = re.compile(r'<a[^>]+href=["\']([^"\']+\.html)["\'][^>]*>(.*?)</a>', re.S | re.I)
    page_urls = [sasac_base + "index.html"]
    if first_html:
        m_prefix = re.search(r"(index_\d+_)\d+\.html", first_html)
        if m_prefix:
            prefix = m_prefix.group(1)
            for pno in range(1, 20):
                page_urls.append(f"{sasac_base}{prefix}{pno}.html")

    sasac_quota = max(1, max_new // 2)
    sasac_got = 0
    for idx, list_url in enumerate(page_urls):
        if added >= max_new or sasac_got >= sasac_quota:
            break
        h = first_html if idx == 0 else http_get(list_url)
        if not h:
            break
        for href, raw_txt in a_re.findall(h):
            if added >= max_new or sasac_got >= sasac_quota:
                break
            title = html.unescape(re.sub(r"<[^>]+>|\s+", " ", raw_txt)).strip()
            if len(title) < 8 or not any(k in title for k in sgcc_kws):
                continue
            full_url = urljoin(sasac_base, href)
            if "sasac.gov.cn" not in full_url:
                continue
            doc_id = make_doc_id("sgcc", full_url)
            if doc_id in items_by_id:
                continue

            page = http_get(full_url)
            if not page:
                continue
            content_html = extract_div_by_marker(
                page,
                [
                    r'<div[^>]+class=["\'][^"\']*zsy_comain[^"\']*["\'][^>]*>',
                    r'<div[^>]+class=["\'][^"\']*zsy_content[^"\']*["\'][^>]*>',
                    r'<div[^>]+class=["\'][^"\']*TRS_Editor[^"\']*["\'][^>]*>',
                ],
            )
            if not content_html:
                continue
            parser = HtmlToMarkdown(full_url)
            parser.feed(content_html)
            body, links = parser.get_result()
            plain_len = len(re.sub(r"\s+", "", body))
            if plain_len < min_chars:
                continue

            pub_date = parse_date_from_text(
                extract_meta(page, "publishdate") or extract_meta(page, "PubDate"), full_url
            )
            source_org = extract_meta(page, "source") or "国家电网有限公司"
            cat = classify_doc(title, "meeting")
            fname = safe_filename(pub_date, doc_id, title)
            meta = {
                "doc_id": doc_id,
                "site": "sgcc",
                "title": title,
                "category": cat,
                "source_column": "国资委·央企联播",
                "source_org": source_org,
                "publish_date": pub_date,
                "doc_number": extract_doc_number(title + "\n" + body),
                "url": full_url,
                "filename": fname,
                "chars": plain_len,
                "attachments": len(links),
            }
            write_doc_md(meta, body, links)
            items_by_id[doc_id] = meta
            added += 1
            sasac_got += 1
            print(f"  + [sgcc/{cat}] {pub_date} {title[:44]} ({plain_len}字) [国资委]")
            if delay > 0:
                time.sleep(delay)

    # 通道 2：中电联官网·会员动态(171) + 行业要闻(169) 中的国家电网官方供稿
    cec_api = "https://cec.org.cn/ms-mcms/mcms"
    for cid, col_label, max_pages in ((171, "中电联·会员动态", 10), (169, "中电联·行业要闻", 6)):
        for pno in range(1, max_pages + 1):
            if added >= max_new:
                break
            raw = http_get(f"{cec_api}/content/list?id={cid}&pageNumber={pno}&pageSize=100")
            if not raw:
                break
            try:
                lst = (json.loads(raw).get("data") or {}).get("list") or []
            except Exception:
                break
            if not lst:
                break
            for row in lst:
                if added >= max_new:
                    break
                aid = row.get("articleID")
                if not aid or row.get("linkUrl") or row.get("mvUrl"):
                    continue
                title = (row.get("basicTitle") or "").replace("^", "").strip()
                if len(title) < 8 or not any(k in title for k in sgcc_kws):
                    continue
                full_url = f"https://www.cec.org.cn/detail/index.html?3-{aid}"
                doc_id = make_doc_id("sgcc", full_url)
                if doc_id in items_by_id:
                    continue

                d_raw = http_get(f"{cec_api}/content/detail?id={aid}")
                if not d_raw:
                    continue
                try:
                    dd = json.loads(d_raw).get("data") or {}
                except Exception:
                    continue
                content_html = dd.get("articleContent") or ""
                if not content_html.strip():
                    continue
                parser = HtmlToMarkdown(full_url)
                parser.feed(content_html)
                body, links = parser.get_result()
                plain_len = len(re.sub(r"\s+", "", body))
                if plain_len < min_chars:
                    continue

                ts = dd.get("publicTime") or row.get("publicTime")
                if ts:
                    val = int(ts)
                    if val > 10**11:
                        val //= 1000
                    pub_date = datetime.fromtimestamp(val, tz=TZ_CN).strftime("%Y-%m-%d")
                else:
                    pub_date = "0000-00-00"
                source_org = (dd.get("source") or "").strip()
                if source_org in ("", "-1", "null", "None"):
                    source_org = "国家电网有限公司"
                cat = classify_doc(title, "meeting")
                fname = safe_filename(pub_date, doc_id, title)
                meta = {
                    "doc_id": doc_id,
                    "site": "sgcc",
                    "title": title,
                    "category": cat,
                    "source_column": col_label,
                    "source_org": source_org,
                    "publish_date": pub_date,
                    "doc_number": extract_doc_number(title + "\n" + body),
                    "url": full_url,
                    "filename": fname,
                    "chars": plain_len,
                    "attachments": len(links),
                }
                write_doc_md(meta, body, links)
                items_by_id[doc_id] = meta
                added += 1
                print(f"  + [sgcc/{cat}] {pub_date} {title[:44]} ({plain_len}字) [中电联]")
                if delay > 0:
                    time.sleep(delay)

    return added


def build_index_md(items_by_id: Dict[str, dict]) -> None:
    items = sorted(
        items_by_id.values(),
        key=lambda x: (x.get("publish_date", ""), x.get("doc_id", "")),
        reverse=True,
    )
    by_site: Dict[str, List[dict]] = {k: [] for k in SITE_META}
    for it in items:
        by_site.setdefault(it["site"], []).append(it)

    out = [
        "# 能源电力权威官网公文参考材料库索引",
        "",
        f"> 自动生成（`python scripts/fetch_energy.py`）；共收录 **{len(items)} 篇** 权威文字版公文与政务材料，源自国家能源局、国家发展改革委、中国南方电网及国家电网专题（国资委/中电联官方供稿）。",
        "> 检索命令：`python scripts/search_corpus.py \"关键词\" --energy`（检索本库）、`python scripts/search_corpus.py \"关键词\" --power`（合并检索中电联 + 本库全部能源电力原文）、`python scripts/search_corpus.py \"关键词\" --layer energy`（检索蒸馏提法层）。",
        "",
        "## 来源总览",
        "",
        "| 站点目录 | 权威机构 | 官网 | 篇数 |",
        "|----------|----------|------|------|",
    ]
    for site, (cn, home) in SITE_META.items():
        out.append(f"| `{site}/` | {cn} | {home} | {len(by_site.get(site, []))} |")

    for site, (cn, _) in SITE_META.items():
        grp = by_site.get(site, [])
        out.append("")
        out.append(f"## {cn}（{len(grp)} 篇）")
        out.append("")
        for it in grp:
            rel = f"{site}/{it['category']}/{it['filename']}"
            dn = f"｜{it['doc_number']}" if it.get("doc_number") else ""
            cat_cn = CATEGORY_META.get(it["category"], (it["category"],))[0][:4]
            out.append(f"- [{it['publish_date']}] [{cat_cn}] [{it['title']}]({rel})（{it['chars']}字{dn}）")

    INDEX_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")


def build_corpus_layer(items_by_id: Dict[str, dict]) -> int:
    items = sorted(
        items_by_id.values(),
        key=lambda x: (x.get("publish_date", ""), x.get("doc_id", "")),
        reverse=True,
    )
    by_site: Dict[str, List[dict]] = {k: [] for k in SITE_META}
    for it in items:
        by_site.setdefault(it["site"], []).append(it)

    out = [
        "# 能源电力多源公文参考材料层（国家能源局 / 国家发改委 / 南方电网 / 国家电网专题）",
        "",
        "> 本文件由 `scripts/fetch_energy.py` 自动从 `references/sources/energy/` 提炼生成，与 `cec-reference.md` 互补构成能源电力行业全口径公文参考层。",
        f"> 收录范围：共 {len(items)} 篇权威公文（国家能源局 {len(by_site['nea'])} 篇、国家发改委能源电力专题 {len(by_site['ndrc'])} 篇、中国南方电网 {len(by_site['csg'])} 篇、国家电网专题 {len(by_site['sgcc'])} 篇）。",
        "> 用法：起草能源电力相关红头通知、规划方案、政策解读、领导讲话/答记者问或央企会议通稿前，运行 `python scripts/search_corpus.py \"关键词\" --power` 一次检索中电联与多源能源电力原文库。",
        "",
    ]

    entry_count = 0
    for site, (cn, _) in SITE_META.items():
        grp = by_site.get(site, [])
        if not grp:
            continue
        out.append(f"## {cn}（{len(grp)} 篇）")
        out.append("")
        for it in grp:
            rel_path = f"references/sources/energy/{site}/{it['category']}/{it['filename']}"
            fpath = ENERGY_DIR / site / it["category"] / it["filename"]
            if not fpath.exists():
                continue
            raw = fpath.read_text(encoding="utf-8")
            parts = raw.split("---\n", 2)
            content = parts[2] if len(parts) >= 3 else raw
            body_lines = [l for l in content.splitlines() if not l.startswith("# ") and not l.startswith("> ")]
            body = "\n".join(body_lines).strip()

            heads = extract_headings(body)
            snippets = extract_key_sentences(body, limit=2)
            bits = []
            if it.get("doc_number"):
                bits.append(f"文号：{it['doc_number']}")
            bits.append(f"分类：{CATEGORY_META[it['category']][0]}")
            bits.append(f"日期：{it['publish_date']}")
            if heads:
                bits.append("结构骨架：" + " / ".join(heads[:6]))
            if snippets:
                joined = " ".join(s.replace("\n", " ") for s in snippets)
                if len(joined) > 260:
                    joined = joined[:257] + "…"
                bits.append("核心表述：" + joined)
            bits.append(f"原文：`{rel_path}`")

            tag = f"{cn}·{it['title']}"
            out.append(f"- **{tag}**：{'；'.join(bits)}。→ {cn}（{site}·{it['publish_date']}）")
            entry_count += 1
        out.append("")

    CORPUS_ENERGY_PATH.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")
    return entry_count


def print_stats() -> None:
    items_by_id = load_manifest()
    if not items_by_id:
        print("能源电力多源参考库为空，请先运行：python scripts/fetch_energy.py")
        return
    by_site = Counter(it["site"] for it in items_by_id.values())
    by_cat = Counter(it["category"] for it in items_by_id.values())
    total_chars = sum(it.get("chars", 0) for it in items_by_id.values())
    print(f"能源电力多源参考库：{len(items_by_id)} 篇 / 约 {total_chars / 10000:.1f} 万字")
    for site, (cn, _) in SITE_META.items():
        print(f"  {site:6s} ({cn}): {by_site.get(site, 0):3d} 篇")
    print("按文种：")
    for cat, (cn, _) in CATEGORY_META.items():
        print(f"  {cat:8s} ({cn}): {by_cat.get(cat, 0):3d} 篇")


def main() -> int:
    parser = argparse.ArgumentParser(description="能源电力权威官网公文多源采集器")
    parser.add_argument("--limit", type=int, default=15, help="本次每站最多新增篇数（默认 15）")
    parser.add_argument("--min-chars", type=int, default=200, help="最小纯文本字数（默认 200）")
    parser.add_argument("--delay", type=float, default=0.08, help="请求间隔秒数（默认 0.08）")
    parser.add_argument("--site", default=None, help="只采集指定站点（nea/ndrc/csg/sgcc），默认全部")
    parser.add_argument("--rebuild-only", action="store_true", help="仅重建本地索引与蒸馏层")
    parser.add_argument("--stats", action="store_true", help="查看本地统计")
    args = parser.parse_args()

    if args.stats:
        print_stats()
        return 0

    items_by_id = load_manifest()
    for did in list(items_by_id.keys()):
        it = items_by_id[did]
        if not (ENERGY_DIR / it["site"] / it["category"] / it["filename"]).exists():
            del items_by_id[did]

    if not args.rebuild_only:
        sites = [args.site.lower()] if args.site else ["nea", "ndrc", "csg", "sgcc"]
        a1 = collect_nea(items_by_id, args.limit, args.min_chars, args.delay) if "nea" in sites else 0
        a2 = collect_ndrc(items_by_id, args.limit, args.min_chars, args.delay) if "ndrc" in sites else 0
        a3 = collect_csg(items_by_id, args.limit, args.min_chars, args.delay) if "csg" in sites else 0
        a4 = collect_sgcc(items_by_id, args.limit, args.min_chars, args.delay) if "sgcc" in sites else 0
        print(f"\n[采集完成] 新增 {a1 + a2 + a3 + a4} 篇（国家能源局 +{a1} / 发改委 +{a2} / 南方电网 +{a3} / 国家电网专题 +{a4}）。")

    save_manifest(items_by_id)
    build_index_md(items_by_id)
    n = build_corpus_layer(items_by_id)
    print(f"[重建完成] 共 {len(items_by_id)} 篇原文，生成 {n} 条蒸馏检索条目。")
    print_stats()
    return 0


if __name__ == "__main__":
    sys.exit(main())
