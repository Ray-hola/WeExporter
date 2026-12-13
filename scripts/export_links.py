#!/usr/bin/env python3
"""把一个会话里出现过的所有链接导出成 Markdown：时间、发送者、标题、链接，按月分组。

文字消息里的网址、链接卡片还原出的原始地址、合并转发里的链接都算。
要在有「完全磁盘访问权限」的终端里运行：python3 scripts/export_links.py "群名或联系人"
结果写到桌面，终端打印文件路径。

进群前的历史本机没有。别人逐条转发过来后，先把那个会话导出来，再用 --before 把那份文件里的链接行
原样放在总表最前面「进群前」一节：python3 scripts/export_links.py "群名" --before 那份.md
"""
import argparse
import os
from pathlib import Path
import re
import sys
import time

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ))
import wechat_pipeline as pipeline  # noqa: E402

LIMIT = 500_000
TRAIL = ".,;:!?)]}>'\""
CARD = re.compile(r"^\[(链接|文件|小程序|卡片|视频号|聊天记录|音乐|视频)\]\s*")
ITEM = re.compile(r"^- .*\]\(<([^>]+)>\)$")


def links(msgs):
    """[(时间, 发送者, 标题, 链接)]，同一条消息里重复的链接只算一次。"""
    out = []
    for m in msgs:
        lines = m["text"].split("\n")
        seen = set()
        for i, line in enumerate(lines):
            for url in pipeline.URL.findall(line):
                url = url.rstrip(TRAIL)
                if url in seen:
                    continue
                seen.add(url)
                # 标题：同一行去掉网址后的文字；卡片的网址单独一行，就用上面最近的一行
                title = line.replace(url, "").strip()
                if not title:
                    title = next((x.strip() for x in reversed(lines[:i]) if x.strip() and not pipeline.URL.search(x)), "")
                out.append((m["time"], m["sender"], CARD.sub("", title)[:120], url))
    return out


def before_lines(path):
    """之前导出的 Markdown 里的链接行，原样保留。"""
    return [line for line in Path(path).expanduser().read_text(encoding="utf-8").splitlines() if ITEM.match(line)]


def render(chat, rows, before=()):
    first, last = (rows[0][0][:10], rows[-1][0][:10]) if rows else ("", "")
    unique = len({r[3] for r in rows})
    parts = [f"# {chat} · 链接历史", "",
             f"> {first} 至 {last} · 共 {len(rows)} 条链接（{unique} 个不重复）· 导出于 {time.strftime('%Y-%m-%d %H:%M')}"]
    if before:
        parts[-1] += f" · 另有进群前 {len(before)} 条"
        parts += ["", "## 进群前", "", "> 别人逐条转发来的，时间是转发的时间，不是当初在群里发的时间。", "", *before]
    month = ""
    for stamp, sender, title, url in rows:
        if stamp[:7] != month:
            month = stamp[:7]
            parts += ["", f"## {month}", ""]
        label = title.replace("[", "［").replace("]", "］") or url
        who = f" {sender}" if sender else ""
        parts.append(f"- {stamp[5:16]}{who} · [{label}](<{url}>)")
    return "\n".join(parts) + "\n"


def main(argv):
    ap = argparse.ArgumentParser(description="把一个会话里出现过的所有链接导出成 Markdown，存到桌面。")
    ap.add_argument("chat", help="群名或联系人")
    ap.add_argument("--before", metavar="FILE", help="进群前那段：之前导出的 Markdown，链接行原样放在最前面")
    args = ap.parse_args(argv)
    chat = args.chat
    try:
        before = before_lines(args.before) if args.before else []
    except OSError as e:
        print("读不到 --before 文件：%s" % e)
        return 1
    cli = os.environ.get("WECHAT_CLI_BIN") or pipeline.wechat_cli_bin()
    print("读取「%s」的全部消息…" % chat)
    try:
        title, msgs = pipeline.query_messages(cli, chat=chat, limit=LIMIT, timeout=900)
    except pipeline.PipelineError as e:
        print(e)
        return 1
    rows = links(msgs)
    out_dir = Path.home() / "Desktop"
    safe = re.sub(r'[\\/:*?"<>|\s]+', "_", title).strip("_")[:40] or "wechat"
    path = out_dir / f"{safe}-链接-{time.strftime('%Y%m%d')}.md"
    path.write_text(render(title, rows, before), encoding="utf-8")
    print("共 %d 条消息，找到 %d 条链接（%d 个不重复）" % (len(msgs), len(rows), len({r[3] for r in rows}))
          + ("，另有进群前 %d 条" % len(before) if before else ""))
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
