#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""search_corpus.py — 分层知识库的排序检索（零第三方依赖）。

为什么有它：1855 条知识按 28 个层文件存放，原检索方式是「读 INDEX.md 找分类 →
grep 层文件」，能命中字面但不会排序，长尾问题容易漏。本脚本对条目做轻量 TF-IDF
排序，让 Step2 磨刀子 / Step4 敲键子 直接拿到最相关的前 N 条。

用法：
    python scripts/search_corpus.py "述职报告 问题"
    python scripts/search_corpus.py "核稿 批复" --top 5
    python scripts/search_corpus.py "讲话稿 开场" --layer blogger --top 10
    python scripts/search_corpus.py "新型电力系统 致辞" --cec --top 5
    python scripts/search_corpus.py "标准 征求意见" --cec --cec-category notice
    python scripts/search_corpus.py "绿电直连 容量电价" --energy --site ndrc --top 5
    python scripts/search_corpus.py "新型电力系统 安全生产" --power --top 6
    python scripts/search_corpus.py "请示 一文一事" --json
    python scripts/search_corpus.py --stats
    python scripts/search_corpus.py --power --stats

设计：
- 中文不切词：查询按空白/标点切成 ≥2 字片段，用「子串计数」当词频；跨条目统计
  文档频率得 IDF；标题命中加权。长片段（>8 字）若整词零命中，自动拆二元组回退。
- 只认 references/corpus/*.md 里以 "- **标题**：正文" 开头的条目（INDEX.md 跳过）。
- 输出：相关度、层文件:行号、标题、命中词、上下文片段；--json 供程序调用。
"""
import argparse
import json
import math
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CORPUS_DIR = ROOT / "references" / "corpus"
CEC_DIR = ROOT / "references" / "sources" / "cec"
ENERGY_DIR = ROOT / "references" / "sources" / "energy"

_SPLIT_RE = re.compile(r"[\s,，。、；;：:!?！？（）()《》〈〉【】\[\]\"'“”‘’\-—…·/\\|]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_K1 = 1.2          # TF 饱和参数
_TITLE_BOOST = 1.8  # 标题命中的权重倍率


def load_entries(layer_filter=None):
    """读取 corpus 分层文件里的知识条目。"""
    entries = []
    for path in sorted(CORPUS_DIR.glob("*.md")):
        if path.name == "INDEX.md":
            continue
        if layer_filter and layer_filter.lower() not in path.name.lower():
            continue
        text = path.read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if not line.startswith("- **"):
                continue
            end = line.find("**", 4)
            if end == -1:
                continue
            title = line[4:end].strip()
            body = line[end + 2:].lstrip("：: ").strip()
            if not title:
                continue
            entries.append({
                "file": path.name,
                "line": lineno,
                "title": title,
                "body": body,
                "text": (title + "。" + body).lower(),
            })
    return entries


def _parse_frontmatter(text):
    """解析 Markdown 顶部简易 YAML frontmatter，返回 (meta_dict, body)。"""
    if not text.startswith("---"):
        return {}, text
    parts = re.split(r"^---\s*$", text, maxsplit=2, flags=re.M)
    if len(parts) < 3:
        return {}, text
    meta = {}
    for line in parts[1].splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        meta[k.strip()] = v.strip().strip('"').strip("'")
    return meta, parts[2].strip()


def load_cec_entries(category_filter=None):
    """读取 references/sources/cec/ 下的中电联公文原文库。"""
    entries = []
    if not CEC_DIR.exists():
        return entries
    for path in sorted(CEC_DIR.rglob("*.md")):
        if path.name == "INDEX.md":
            continue
        cat = path.parent.name
        if category_filter and category_filter.lower() != cat.lower():
            continue
        text = path.read_text(encoding="utf-8")
        meta, body = _parse_frontmatter(text)
        title = meta.get("title") or path.stem
        rel = path.relative_to(ROOT).as_posix()
        pub_date = meta.get("publish_date", "")
        source_org = meta.get("source_org", "")
        entries.append({
            "file": rel,
            "line": 1,
            "title": title,
            "body": body,
            "text": (title + "。" + source_org + "。" + body).lower(),
            "category": cat,
            "site": "cec",
            "publish_date": pub_date,
            "source_org": source_org,
        })
    return entries


def load_energy_entries(site_filter=None, category_filter=None):
    """读取 references/sources/energy/ 下的多源能源电力公文原文库（nea/ndrc/csg）。"""
    entries = []
    if not ENERGY_DIR.exists():
        return entries
    for path in sorted(ENERGY_DIR.rglob("*.md")):
        if path.name == "INDEX.md":
            continue
        rel_parts = path.relative_to(ENERGY_DIR).parts
        site = rel_parts[0] if len(rel_parts) >= 3 else "energy"
        cat = rel_parts[1] if len(rel_parts) >= 3 else path.parent.name
        if site_filter and site_filter.lower() != site.lower():
            continue
        if category_filter and category_filter.lower() != cat.lower():
            continue
        text = path.read_text(encoding="utf-8")
        meta, body = _parse_frontmatter(text)
        title = meta.get("title") or path.stem
        rel = path.relative_to(ROOT).as_posix()
        pub_date = meta.get("publish_date", "")
        source_org = meta.get("source_org") or meta.get("site_cn", "")
        entries.append({
            "file": rel,
            "line": 1,
            "title": title,
            "body": body,
            "text": (title + "。" + source_org + "。" + body).lower(),
            "category": cat,
            "site": site,
            "publish_date": pub_date,
            "source_org": source_org,
        })
    return entries


def load_power_entries(site_filter=None, category_filter=None):
    """合并读取中电联（cec）与多源能源电力（nea/ndrc/csg）全部原文库。"""
    entries = []
    if not site_filter or site_filter.lower() == "cec":
        entries.extend(load_cec_entries(category_filter))
    if not site_filter or site_filter.lower() != "cec":
        entries.extend(load_energy_entries(site_filter, category_filter))
    return entries


def query_terms(query):
    """查询切分：空白/标点分段，丢掉单字噪声。"""
    segs = [s.strip().lower() for s in _SPLIT_RE.split(query)]
    return list(dict.fromkeys(s for s in segs if len(s) >= 2))


def _expand_terms(terms, entries):
    """整词零命中且较长时，拆成二元组回退；返回 (terms, df)。"""
    df = {}
    expanded = []
    for t in terms:
        if t not in df:
            df[t] = sum(1 for e in entries if t in e["text"])
        if df[t] == 0 and len(t) >= 4 and _CJK_RE.search(t):
            for i in range(len(t) - 1):
                g = t[i:i + 2]
                if g not in df:
                    df[g] = sum(1 for e in entries if g in e["text"])
                expanded.append(g)
        else:
            expanded.append(t)
    return list(dict.fromkeys(expanded)), df


def _snippet(body, terms, idf, width=70):
    """取命中词附近的一小段上下文。"""
    low = body.lower()
    best = None
    for t in terms:
        pos = low.find(t)
        if pos == -1:
            continue
        if best is None or idf.get(t, 0) > best[1]:
            best = (pos, idf.get(t, 0), t)
    if best is None:
        head = body[: width * 2].replace("\n", " ")
        return head + ("…" if len(body) > width * 2 else "")
    pos, _, term = best
    start = max(0, pos - width)
    end = min(len(body), pos + len(term) + width)
    return ("…" if start > 0 else "") + body[start:end].replace("\n", " ") + ("…" if end < len(body) else "")


def search(query, entries, top=8, min_score=0.0):
    """返回按相关度降序的命中条目列表。"""
    terms = query_terms(query)
    if not terms:
        return []
    terms, df = _expand_terms(terms, entries)
    n = len(entries)
    idf = {t: math.log((n + 1) / (df.get(t, 0) + 0.5)) + 1.0 for t in terms}

    hits = []
    for e in entries:
        score = 0.0
        present = 0
        matches = {}
        title_low = e["title"].lower()
        for t in terms:
            tf = e["text"].count(t)
            if not tf:
                continue
            present += 1
            matches[t] = tf
            score += tf / (tf + _K1) * idf[t] * (_TITLE_BOOST if t in title_low else 1.0)
        if score <= 0:
            continue
        score *= 0.6 + 0.4 * (present / len(terms))
        if score < min_score:
            continue
        hit = {
            "score": round(score, 4),
            "file": e["file"],
            "line": e["line"],
            "title": e["title"],
            "matches": matches,
            "snippet": _snippet(e["body"], terms, idf),
        }
        if "category" in e:
            hit["category"] = e["category"]
            hit["site"] = e.get("site", "")
            hit["publish_date"] = e.get("publish_date", "")
            hit["source_org"] = e.get("source_org", "")
        hits.append(hit)

    hits.sort(key=lambda h: (-h["score"], h["file"], h["line"]))
    return hits[:top]


def _stats(entries, mode="corpus"):
    by_group = {}
    for e in entries:
        if mode == "corpus":
            key = e["file"]
        elif mode == "cec":
            key = e.get("category")
        else:
            key = f"{e.get('site', 'unknown')}/{e.get('category', 'unknown')}"
        by_group[key] = by_group.get(key, 0) + 1
    total_chars = sum(len(e["text"]) for e in entries)
    if mode != "corpus":
        label = {"cec": "中电联原文参考库", "energy": "能源电力多源原文库", "power": "能源电力全量原文库（中电联+能源局+发改委+南网）"}[mode]
        print(f"{label}：{len(by_group)} 组 / {len(entries)} 篇 / 约 {total_chars / 10000:.1f} 万字符")
        for name, cnt in sorted(by_group.items(), key=lambda x: (-x[1], x[0])):
            print(f"  {cnt:4d} 篇  {name}")
    else:
        print(f"知识库：{len(by_group)} 层 / {len(entries)} 条 / 约 {total_chars / 10000:.0f} 万字符")
        for name, cnt in sorted(by_group.items(), key=lambda x: (-x[1], x[0])):
            print(f"  {cnt:4d} 条  {name}")


def main():
    parser = argparse.ArgumentParser(
        description="分层知识库与能源电力参考库排序检索（TF-IDF，零依赖）",
        epilog="示例：python scripts/search_corpus.py \"核稿 批复\" --top 5",
    )
    parser.add_argument("query", nargs="*", help="检索词，空格分隔多个词")
    parser.add_argument("--top", type=int, default=8, help="返回条数（默认 8）")
    parser.add_argument("--layer", default=None, help="只搜文件名包含该串的层（如 hegao / blogger / cec / energy）")
    parser.add_argument("--cec", action="store_true", help="只检索 references/sources/cec/ 中电联公文原文库")
    parser.add_argument("--energy", action="store_true", help="只检索 references/sources/energy/ 国家能源局/发改委/南网原文库")
    parser.add_argument("--power", action="store_true", help="合并检索中电联 + 国家能源局/发改委/南网全部能源电力原文库")
    parser.add_argument("--site", default=None, help="配合 --energy/--power 按来源机构过滤（cec/nea/ndrc/csg/sgcc）")
    parser.add_argument("--category", "--cec-category", dest="category", default=None,
                        help="配合 --cec/--energy/--power 按文种过滤（notice/speech/report/meeting）")
    parser.add_argument("--min-score", type=float, default=0.0, help="最低相关度")
    parser.add_argument("--json", action="store_true", help="JSON 输出")
    parser.add_argument("--stats", action="store_true", help="只显示知识库统计")
    args = parser.parse_args()

    mode = "corpus"
    if args.power:
        mode = "power"
        entries = load_power_entries(args.site, args.category)
    elif args.energy:
        mode = "energy"
        entries = load_energy_entries(args.site, args.category)
    elif args.cec:
        mode = "cec"
        entries = load_cec_entries(args.category)
    else:
        entries = load_entries(args.layer)
    if not entries:
        print("错误：没有匹配的条目（检查 --layer / --site / --category）", file=sys.stderr)
        return 2

    if args.stats:
        _stats(entries, mode=mode)
        return 0

    query = " ".join(args.query).strip()
    if not query:
        parser.print_help()
        return 2

    t0 = time.time()
    hits = search(query, entries, top=args.top, min_score=args.min_score)
    took_ms = (time.time() - t0) * 1000

    if args.json:
        print(json.dumps({
            "query": query,
            "total_entries": len(entries),
            "hits": len(hits),
            "took_ms": round(took_ms, 1),
            "results": hits,
        }, ensure_ascii=False, indent=2))
        return 0

    print(f"检索「{query}」：{len(hits)} 条命中 / 共 {len(entries)} 条（{took_ms:.0f} ms）")
    for i, h in enumerate(hits, 1):
        m = " ".join(f"{t}×{c}" for t, c in h["matches"].items())
        if mode != "corpus":
            meta_tag = "｜".join(x for x in (h.get("site"), h.get("category"), h.get("publish_date"), h.get("source_org")) if x)
            print(f"\n{i}. {h['score']:.2f}  [{meta_tag}]  {h['file']}")
        else:
            print(f"\n{i}. {h['score']:.2f}  {h['file']}:{h['line']}")
        print(f"   {h['title']}")
        print(f"   命中：{m}")
        print(f"   {h['snippet']}")
    if not hits:
        print("（无命中：换个更短的关键词，或用 --layer 缩小范围）")
    return 0


if __name__ == "__main__":
    sys.exit(main())