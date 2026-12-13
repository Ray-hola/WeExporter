"""把一个会话里出现过的所有链接导出成 Markdown：时间、发送者、标题、链接，按月分组。
控制台的「导出链接」和 scripts/export_links.py 共用。

文字消息里的网址、链接卡片还原出的原始地址、合并转发里的链接都算。
进群前的历史本机没有：别人逐条转发过来后，把那份导出里的链接行存进设置目录的 links-before/<会话名>.md，
以后导出这个会话都放在最前面「进群前」一节。
"""
import os
from pathlib import Path
import re
import time

import wechat_pipeline as pipeline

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


def safe_name(title: str) -> str:
    return re.sub(r'[\\/:*?"<>|\s]+', "_", title).strip("_")[:40] or "wechat"


def before_lines(path):
    """之前导出的 Markdown 里的链接行，原样保留。"""
    return [line for line in Path(path).expanduser().read_text(encoding="utf-8").splitlines() if ITEM.match(line)]


def load_before(store: Path, title: str) -> list:
    path = store / f"{safe_name(title)}.md"
    return before_lines(path) if path.is_file() else []


def save_before(store: Path, title: str, lines: list) -> Path:
    """存进设置目录（权限 600），原来那份文件之后可以删。"""
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = store / f"{safe_name(title)}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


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


def export(cli: str, chat: str, store: Path, new_before=None) -> dict:
    """读这个会话的全部消息导出链接；new_before 是新给的进群前链接行，先存起来再用。"""
    title, msgs = pipeline.query_messages(cli, chat=chat, limit=LIMIT, timeout=900)
    if new_before is not None:
        save_before(store, title, new_before)
    rows = links(msgs)
    before = load_before(store, title)
    return {"filename": f"{safe_name(title)}-链接-{time.strftime('%Y%m%d')}.md", "content": render(title, rows, before),
            "messages": len(msgs), "count": len(rows), "unique": len({r[3] for r in rows}), "before": len(before)}
