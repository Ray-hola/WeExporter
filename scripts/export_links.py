#!/usr/bin/env python3
"""把一个会话里出现过的所有链接导出成 Markdown，存到桌面（控制台查询历史里的「导出链接」是同一份）。

要在有「完全磁盘访问权限」的终端里运行：python3 scripts/export_links.py "群名或联系人"
进群前的历史本机没有。别人逐条转发过来后，先把那个会话导出来，再用 --before 给一次那份文件：
python3 scripts/export_links.py "群名" --before 那份.md
里面的链接行会存进设置目录（.local/links-before/），以后导出这个会话都自动放在最前面「进群前」一节。
"""
import argparse
import os
from pathlib import Path
import sys

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ))
import weexporter_cli  # noqa: E402
import wechat_links  # noqa: E402
import wechat_pipeline as pipeline  # noqa: E402


def main(argv):
    ap = argparse.ArgumentParser(description="把一个会话里出现过的所有链接导出成 Markdown，存到桌面。")
    ap.add_argument("chat", help="群名或联系人")
    ap.add_argument("--before", metavar="FILE", help="进群前那段：之前导出的 Markdown，链接行存起来，以后都放在最前面")
    args = ap.parse_args(argv)
    try:
        new = wechat_links.before_lines(args.before) if args.before else None
    except OSError as e:
        print("读不到 --before 文件：%s" % e)
        return 1
    cli = os.environ.get("WECHAT_CLI_BIN") or pipeline.wechat_cli_bin()
    store = weexporter_cli.default_config().with_name("links-before")
    print("读取「%s」的全部消息…" % args.chat)
    try:
        r = wechat_links.export(cli, args.chat, store, new)
    except pipeline.PipelineError as e:
        print(e)
        return 1
    path = Path.home() / "Desktop" / r["filename"]
    path.write_text(r["content"], encoding="utf-8")
    print("共 %d 条消息，找到 %d 条链接（%d 个不重复）" % (r["messages"], r["count"], r["unique"])
          + ("，另有进群前 %d 条" % r["before"] if r["before"] else ""))
    if new is not None:
        print("进群前 %d 条已存进 %s，以后导出（包括控制台里的「导出链接」）都会带上，原文件可以删了" % (len(new), store))
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
