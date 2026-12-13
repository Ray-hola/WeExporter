#!/usr/bin/env python3
"""把链接卡片并入链接留存，再生成链接知识本 links.json 和 links.md。

链接卡片来自 tools/extract_link_urls.py 的输出，用 --add 并入 --links 指定的留存文件，不删除已有记录。
直接贴在正文里的网址从消息留存 merged_messages.json 里找。
按完整网址去重。同一网址再次出现时，只补充 appearances。
"""
import argparse
import json
import os
import re
from collections import defaultdict

URL = re.compile(r"https?://[^\s<>\"'，。；：！？、（）【】「」《》]+")
TRAILING = ".,;:!?)]}'\""


def load_json(path, default):
    if not path or not os.path.exists(path):
        return default
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_private(path, text):
    os.makedirs(os.path.dirname(os.path.abspath(path)), mode=0o700, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)


def card_key(c):
    return (c.get("local_id"), c.get("time_taipei"), c.get("url"))


def merge_cards(links_path, add_paths):
    store = load_json(links_path, {"cards": []})
    cards = store["cards"]
    have = {card_key(c) for c in cards}
    added = 0
    for path in add_paths:
        data = load_json(path, {})
        if "error" in data:
            raise SystemExit("%s：%s" % (path, data["error"]))
        for item in data.get("items", []):
            if card_key(item) not in have:
                have.add(card_key(item))
                cards.append(item)
                added += 1
    cards.sort(key=lambda c: (c.get("time_taipei") or "", c.get("local_id") or 0))
    write_private(links_path, json.dumps(store, ensure_ascii=False, indent=2))
    return cards, added


def bare_links(archive, card_minutes):
    """正文里直接贴出的网址。被截断的（带 ...）不算；同一分钟已有同网址的链接卡片，视为同一条消息，也不算。"""
    out = []
    for m in archive:
        minute = (m.get("time_taipei") or "")[:16]
        for url in URL.findall(m.get("text") or ""):
            if "..." in url or "…" in url:
                continue
            url = url.rstrip(TRAILING)
            if (url, minute) in card_minutes:
                continue
            out.append({
                "url": url,
                "title": "",
                "des": "",
                "source": "",
                "kind": "裸链接",
                "sender": m.get("sender") or "",
                "time_taipei": minute,
                "seq": m.get("seq"),
            })
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--links", required=True, help="链接卡片留存 links_merged.json，没有就新建")
    ap.add_argument("--add", action="append", default=[], help="extract_link_urls.py 的 JSON 输出，可写多次")
    ap.add_argument("--archive", default="", help="消息留存 merged_messages.json，用来找正文里直接贴出的网址")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--chat", default="")
    args = ap.parse_args()

    cards, added = merge_cards(args.links, args.add)
    entries = []
    for c in cards:
        entries.append({
            "url": c.get("url") or "",
            "title": c.get("title") or "",
            "des": c.get("des") or "",
            "source": c.get("source") or "",
            "kind": "引用的链接卡片" if c.get("kind") == "quoted_link_card" else "链接卡片",
            "sender": c.get("sender") or c.get("sender_username") or "",
            "time_taipei": (c.get("time_taipei") or "")[:16],
            "seq": c.get("local_id"),
        })
    card_minutes = {(e["url"], e["time_taipei"]) for e in entries}
    entries += bare_links(load_json(args.archive, []), card_minutes)

    entries = [e for e in entries if e["url"]]
    entries.sort(key=lambda e: (e["time_taipei"], e["seq"] or 0, e["url"]))

    groups = {}
    order = []
    for e in entries:
        if e["url"] not in groups:
            groups[e["url"]] = []
            order.append(e["url"])
        groups[e["url"]].append(e)

    notebook = []
    for url in order:
        apps = groups[url]
        notebook.append({
            "url": url,
            "title": next((a["title"] for a in apps if a["title"]), ""),
            "des": next((a["des"] for a in apps if a["des"]), ""),
            "source": next((a["source"] for a in apps if a["source"]), ""),
            "kinds": sorted(set(a["kind"] for a in apps)),
            "first_seen_taipei": min(a["time_taipei"] for a in apps),
            "appearances": [{
                "time_taipei": a["time_taipei"],
                "sender": a["sender"],
                "kind": a["kind"],
                "seq": a["seq"],
            } for a in apps],
        })
    notebook.sort(key=lambda n: (n["first_seen_taipei"], n["appearances"][0]["seq"] or 0))

    os.makedirs(args.out_dir, mode=0o700, exist_ok=True)
    write_private(os.path.join(args.out_dir, "links.json"), json.dumps({
        "note": "链接知识本。按完整网址去重，同一网址的多次出现记在 appearances。"
                "链接卡片的 seq 是微信的 local_id，裸链接的 seq 是消息留存里的编号。",
        "chat": args.chat,
        "unique_urls": len(notebook),
        "appearances": len(entries),
        "links": notebook,
    }, ensure_ascii=False, indent=2))

    by_source = defaultdict(list)
    for n in notebook:
        by_source[n["source"] or "直接贴出的网址"].append(n)
    sources = sorted(by_source, key=lambda s: (s == "直接贴出的网址", -len(by_source[s]), s))

    lines = [
        "# 微信链接知识本",
        "",
        "同一网址只列一次，重复出现写在该条下面。",
        "",
        "目前 %d 个不同网址，共出现 %d 次。" % (len(notebook), len(entries)),
        "",
        "## 按来源",
        "",
    ]
    for s in sources:
        lines.append("- %s：%d 个" % (s, len(by_source[s])))
    lines.append("")
    for s in sources:
        lines.append("## %s" % s)
        lines.append("")
        for n in by_source[s]:
            title = n["title"] or n["url"]
            lines.append("- [%s](%s)" % (title, n["url"]))
            if n["des"]:
                lines.append("  - 摘要：%s" % n["des"])
            for a in n["appearances"]:
                ref = ("留存 #%s" if a["kind"] == "裸链接" else "local_id %s") % a["seq"]
                lines.append("  - %s 台北，%s，%s，%s" % (a["time_taipei"], a["sender"], a["kind"], ref))
        lines.append("")
    lines.append("## 按时间")
    lines.append("")
    for n in notebook:
        title = n["title"] or n["url"]
        src = n["source"] or "直接贴出的网址"
        lines.append("- %s [%s](%s)，%s" % (n["first_seen_taipei"], title, n["url"], src))
    lines.append("")
    write_private(os.path.join(args.out_dir, "links.md"), "\n".join(lines))
    print(json.dumps({"cards_added": added, "unique_urls": len(notebook), "appearances": len(entries)},
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
