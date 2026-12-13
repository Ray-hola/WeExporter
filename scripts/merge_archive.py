#!/usr/bin/env python3
"""把 wechat-cli history --format json 的输出追加进留存。

不删除已有记录。相同时间和正文的消息按出现次数保留，不把不同消息误当成重复删掉。
wechat-cli 按本机时区显示时间，记为 time_local，再换算出台北时间 time_taipei。
"""
import argparse
import json
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

LINE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\] (.*)$", re.S)
TAIPEI = timezone(timedelta(hours=8))


def parse_item(item):
    if isinstance(item, dict):
        return item
    m = LINE.match(item)
    if not m:
        return {"time_local": "", "sender": "", "text": item}
    time_local, rest = m.group(1), m.group(2)
    if rest.startswith("[系统] "):
        sender, text = "[系统]", rest[len("[系统] "):]
    elif ": " in rest:
        sender, text = rest.split(": ", 1)
    else:
        sender, text = "", rest
    return {"time_local": time_local, "sender": sender, "text": text}


def taipei(local, tz):
    """tz 为 None 时按本机时区。夏令时由时区库处理。"""
    if not local:
        return ""
    t = datetime.strptime(local, "%Y-%m-%d %H:%M")
    if tz:
        t = t.replace(tzinfo=tz)
    return t.astimezone(TAIPEI).strftime("%Y-%m-%d %H:%M")


def key_of(msg):
    return (msg.get("time_local", ""), msg.get("sender", ""), msg.get("text", ""))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--history", required=True, help="wechat-cli history 的 JSON")
    ap.add_argument("--archive", required=True, help="merged_messages.json")
    ap.add_argument("--source", default="hook")
    ap.add_argument("--tz", default="", help="wechat-cli 显示时间所用的时区，如 America/Chicago；默认本机时区")
    args = ap.parse_args()
    tz = ZoneInfo(args.tz) if args.tz else None

    raw = json.load(open(args.history, encoding="utf-8"))
    incoming = raw["messages"] if isinstance(raw, dict) else raw
    incoming = [parse_item(x) for x in incoming]

    if os.path.exists(args.archive):
        archive = json.load(open(args.archive, encoding="utf-8"))
    else:
        archive = []
    for m in archive:
        if "time_chicago" in m:  # 旧版留存的字段名
            m["time_local"] = m.pop("time_chicago")

    from collections import Counter
    have = Counter(key_of(m) for m in archive)
    seen = Counter()
    added = 0
    next_seq = max((m.get("seq") or 0) for m in archive) + 1 if archive else 1
    for item in incoming:
        k = key_of(item)
        seen[k] += 1
        if seen[k] <= have[k]:
            continue
        archive.append({
            "seq": next_seq,
            "time_local": item.get("time_local", ""),
            "time_taipei": item.get("time_taipei") or taipei(item.get("time_local", ""), tz),
            "sender": item.get("sender", ""),
            "text": item.get("text", ""),
            "in_raw": args.source,
        })
        next_seq += 1
        added += 1

    archive.sort(key=lambda m: (m.get("time_local", ""), m.get("seq") or 0))
    os.makedirs(os.path.dirname(os.path.abspath(args.archive)), exist_ok=True)
    with open(args.archive, "w", encoding="utf-8") as f:
        json.dump(archive, f, ensure_ascii=False, indent=2)
    os.chmod(args.archive, 0o600)

    txt = os.path.splitext(args.archive)[0] + ".txt"
    with open(txt, "w", encoding="utf-8") as f:
        f.write("# 全部消息（按时间排序，时间为台北/本机），共 %d 条\n\n" % len(archive))
        for m in archive:
            f.write("#%s [台北 %s | 本机 %s] %s: %s\n\n" % (
                m.get("seq"), m.get("time_taipei"), m.get("time_local"),
                m.get("sender"), m.get("text"),
            ))
    os.chmod(txt, 0o600)
    print(json.dumps({"added": added, "total": len(archive)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
