"""wechat-cli 增强入口：把卡片和媒体消息还原成可读的完整内容。

上游 wechat-cli 0.2.4 格式化类型 49 的卡片时只留标题，原始链接、摘要、来源、文件大小、
合并转发里的每条消息都丢了，有的只剩「[链接/文件]」；语音、视频、位置、名片、撤回则把整段 XML
原样贴在标签后面。这些信息其实都在消息的 XML 里。

这里不改 vendor/ 里的原样源码，而是运行时替换 wechat_cli.core.messages 里的
_format_app_message_text 和 _format_message_text，再照常进入 wechat-cli 的命令行。只能用于 Python 版 wechat-cli（项目 .venv）；npm 的编译版没法替换。
控制台查询历史时（环境变量 WECHAT_PLUS_MEDIA=1）还会替换 _build_history_line 和 _build_search_entry，
在图片、视频、表情消息末尾附一个 ⟦img:相对路径⟧ 之类的标记，控制台据此显示缩略图；导出和监控转发不带这个标记。
升级 wechat-cli 时要核对这几个内部函数名和参数是否还在。
"""
from __future__ import annotations

import atexit
import hashlib
from collections import Counter
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET

import wechat_media

MAX_XML = 1_000_000  # 上游限 2 万字符，合并转发的聊天记录常常超过
UNSAFE = re.compile(r"<!DOCTYPE|<!ENTITY", re.I)
DESC_MAX = 200
RECORD_MAX = 100  # 合并转发最多展开多少条
RECORD_TEXT_MAX = 300
RECORD_TYPES = {"2": "[图片]", "3": "[语音]", "4": "[视频]", "6": "[位置]", "15": "[视频]", "17": "[聊天记录]"}
TRANSFER = {"1": "转账", "3": "已收款", "4": "已退还"}
MEDIA_TYPES = (3, 34, 42, 43, 48, 10002)
MEDIA_KINDS = {3: "img", 43: "video"}
CHAT_ALIASES = {"文件传输助手": "filehelper", "filehelper": "filehelper"}  # 通讯录里可能没有它
WORK_CHAT = re.compile(r"[\w.-]+@(?:qy_[ug]|openim)")  # 企业微信会话：通讯录里常常没名字，会话列表里就显示这个 username
MD5_BYTES = re.compile(rb"[0-9a-f]{32}")
XML_MD5 = re.compile(r'\bmd5="([0-9a-f]{32})"|<md5>([0-9a-f]{32})</md5>')
ROUTES = Counter()  # 每类媒体各靠哪一步找到文件，WECHAT_PLUS_MEDIA_STATS=1 时退出前打到 stderr（探针用）
MISSES = []  # 没找到文件的图片、视频：只有编号和 md5，探针拿去对本机目录里的文件名


def _clean(text, limit: int = 0) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[:limit] + "…" if limit and len(text) > limit else text


def _parse(content: str):
    if not content or len(content) > MAX_XML or UNSAFE.search(content):
        return None
    start = content.find("<")
    try:
        return ET.fromstring(content[start:]) if start >= 0 else None
    except ET.ParseError:
        return None


def _size(raw) -> str:
    try:
        n = float(raw)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" if unit == "B" else "%.1f %s") % (n, unit)
        n /= 1024
    return ""


def _lines(*parts) -> str:
    return "\n".join(p for p in parts if p)


def _link_card(label: str, app, title: str) -> str:
    source = _clean(app.findtext("sourcedisplayname") or app.findtext(".//mmreader/category/name")
                    or app.findtext("appinfo/appname"))
    url = (app.findtext("url") or "").strip()
    desc = _clean(app.findtext("des"), DESC_MAX)
    head = "[%s] %s" % (label, title or "（无标题）") + ("（%s）" % source if source and source != title else "")
    # 链接放第二行：search 结果每条截到 300 字，放后面容易被截掉
    return _lines(head, url, desc if desc != title else "")


def _record(app, title: str) -> str:
    """合并转发的聊天记录：recorditem 里是又一层 XML，逐条展开。"""
    root = _parse(app.findtext("recorditem") or "")
    items = root.findall(".//datalist/dataitem") if root is not None else []
    out = ["[聊天记录] %s" % (title or "聊天记录") + ("（%d 条）" % len(items) if items else "")]
    for item in items[:RECORD_MAX]:
        kind = item.get("datatype", "")
        name = _clean(item.findtext("sourcename"))
        when = _clean(item.findtext("sourcetime"))
        if kind == "5":
            body = _lines("[链接] " + _clean(item.findtext("datatitle")),
                          (item.findtext(".//link") or item.findtext(".//weburlitem/link") or "").strip())
        elif kind == "8":
            body = "[文件] " + _clean(item.findtext("datatitle"))
        elif kind in RECORD_TYPES:
            body = (RECORD_TYPES[kind] + " " + _clean(item.findtext("datatitle"))).strip()
        else:
            body = _clean(item.findtext("datadesc") or item.findtext("datatitle"), RECORD_TEXT_MAX) or "[消息]"
        out.append("  %s%s：%s" % (name or "?", " " + when if when else "", body.replace("\n", "\n    ")))
    if len(items) > RECORD_MAX:
        out.append("  …还有 %d 条" % (len(items) - RECORD_MAX))
    return "\n".join(out)


def _quote(app, title: str) -> str:
    ref = app.find(".//refermsg")
    text = title or "[引用消息]"
    if ref is None:
        return text
    who = _clean(ref.findtext("displayname"))
    content = ref.findtext("content") or ""
    if (ref.findtext("type") or "").strip() == "49":
        quoted = (format_card(content) or "[卡片]").split("\n")[0]
    else:
        quoted = _clean(content, DESC_MAX)
    return text + "\n  ↳ " + ("回复 %s: " % who if who else "回复: ") + quoted


def format_card(content: str, sub_type: int = 0) -> str | None:
    """把一条卡片消息的 XML 格式化成可读文字；认不出来返回 None，交回上游处理。"""
    if not content or UNSAFE.search(content):
        return None
    root = _parse(content)
    if root is None:
        return _fallback(content)
    app = root if root.tag == "appmsg" else root.find(".//appmsg")
    if app is None:
        return None
    title = _clean(app.findtext("title"))
    try:
        kind = int((app.findtext("type") or "").strip() or sub_type)
    except ValueError:
        kind = sub_type

    if kind == 5:
        return _link_card("链接", app, title)
    if kind in (6, 74):
        size = _size(app.findtext("appattach/totallen"))
        return "[文件] %s" % (title or "（未命名）") + ("（%s）" % size if size else "")
    if kind == 19:
        return _record(app, title)
    if kind == 57:
        return _quote(app, title)
    if kind in (33, 36, 44):
        name = _clean(app.findtext("sourcedisplayname") or app.findtext("weappinfo/appname"))
        return "[小程序] %s" % title + ("（%s）" % name if name and name != title else "")
    if kind in (51, 63):
        feed = app.find("finderFeed") if kind == 51 else app.find("finderLive")
        nick = _clean(feed.findtext("nickname")) if feed is not None else ""
        desc = _clean(feed.findtext("desc"), DESC_MAX) if feed is not None else ""
        line = "[%s] %s" % ("视频号" if kind == 51 else "直播", "：".join(x for x in (nick, desc or title) if x))
        media = feed.find("mediaList/media") if kind == 51 and feed is not None else None
        if media is None:
            return line
        if (media.findtext("mediaType") or "").strip() == "2":  # 图文：几张图
            count = _int(feed.findtext("mediaCount"))
            return line + ("（%d 张图）" % count if count else "（图文）")
        play = _int(media.findtext("videoPlayDuration"))
        return line + ("（%d:%02d）" % divmod(play, 60) if play else "")
    if kind == 2000:
        pay = app.find("wcpayinfo")
        if pay is None:
            return "[转账]"
        label = TRANSFER.get((pay.findtext("paysubtype") or "").strip(), "转账")
        return " ".join(x for x in ("[%s]" % label, _clean(pay.findtext("feedesc")), _clean(pay.findtext("pay_memo"))) if x)
    if kind == 2001:
        pay = app.find("wcpayinfo")
        wish = _clean(pay.findtext("sendertitle") or pay.findtext("receivertitle")) if pay is not None else ""
        return "[红包] " + (wish or title)
    if kind == 3:
        return _link_card("音乐", app, title)
    if kind == 4:
        return _link_card("视频", app, title)
    if kind == 53:
        return "[接龙] " + (app.findtext("title") or "").strip()
    if kind == 87:
        notice = (app.findtext(".//textannouncement") or root.findtext(".//textannouncement") or "").strip()
        return "[群公告] " + (notice or title)
    if kind == 62:
        return title or "[拍一拍]"
    if kind == 24:
        return _lines("[笔记] " + title, _clean(app.findtext("des"), DESC_MAX))
    if kind == 17:
        return "[位置共享]"
    if kind == 8:
        return "[表情]"
    if kind == 2:
        return "[图片]"
    if title or app.findtext("url"):
        return _link_card("卡片", app, title)
    return None


def _int(raw) -> int:
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return 0


def format_media(base_type: int, content: str) -> str | None:
    """图片、语音、视频、位置、名片、撤回：从消息 XML 里取出可读信息；取不到返回 None，交回上游。"""
    if not content or UNSAFE.search(content):
        return None
    root = _parse(content)
    if root is None:
        return None
    if base_type == 3:
        img = root.find(".//img")
        size = _size(max(_int(img.get("hdlength")), _int(img.get("length")))) if img is not None else ""
        return "[图片]" + ("（%s）" % size if size else "")
    if base_type == 34:
        voice = root.find(".//voicemsg")
        if voice is None:
            return "[语音]"
        sec = max(1, round(_int(voice.get("voicelength")) / 1000)) if _int(voice.get("voicelength")) else 0
        trans = root.find(".//voicetrans")
        text = _clean(trans.get("transtext")) if trans is not None else ""
        return "[语音]" + (" %d 秒" % sec if sec else "") + ("：" + text if text else "")
    if base_type == 43:
        video = root.find(".//videomsg")
        if video is None:
            return "[视频]"
        play, size = _int(video.get("playlength")), _size(video.get("length"))
        return "[视频]" + (" %d:%02d" % divmod(play, 60) if play else "") + ("（%s）" % size if size else "")
    if base_type == 48:
        loc = root.find(".//location")
        if loc is None:
            return "[位置]"
        place = " · ".join(x for x in (_clean(loc.get("poiname")), _clean(loc.get("label"))) if x)
        coord = "（%s, %s）" % (loc.get("x"), loc.get("y")) if loc.get("x") and loc.get("y") else ""
        return "[位置] " + (place or "未命名地点") + coord
    if base_type == 42:
        card = root if root.get("username") else root.find(".//*[@username]")
        if card is None:
            return "[名片]"
        name, alias = _clean(card.get("nickname")), _clean(card.get("alias"))
        if (card.get("username") or "").startswith("gh_"):
            return "[公众号名片] " + (name or "未命名")
        return "[名片] " + (name or "未命名") + ("（微信号 %s）" % alias if alias else "")
    if base_type == 10002:
        sys_msg = root if root.tag == "sysmsg" else root.find(".//sysmsg")
        kind = sys_msg.get("type") if sys_msg is not None else ""
        if kind == "revokemsg":
            return "[撤回] " + (_clean(root.findtext(".//replacemsg")) or "撤回了一条消息")
        if kind == "pat":
            return "[拍一拍]"
        text = _clean(root.findtext(".//replacemsg") or root.findtext(".//content") or "", DESC_MAX)
        return "[系统] " + text if text else "[系统消息]"
    return None


def _fallback(content: str) -> str | None:
    """XML 解析不了（截断、编码问题）时，尽量用正则捞出标题和链接。"""
    if not content or "<appmsg" not in content:
        return None
    title = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", content, re.S)
    url = re.search(r"<url>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</url>", content, re.S)
    title = _clean(title.group(1)) if title else ""
    url = url.group(1).strip().replace("&amp;", "&") if url else ""
    return _lines("[卡片] " + title if title else "[卡片]", url) if title or url else None


def install(messages) -> None:
    """替换上游的卡片和媒体格式化；新格式化认不出或出错时回到上游原逻辑。"""
    original_card = messages._format_app_message_text
    original_text = messages._format_message_text

    def card(content, local_type, *args, **kwargs):
        try:
            text = format_card(content, messages._split_msg_type(local_type)[1])
        except Exception:
            text = None
        return text or original_card(content, local_type, *args, **kwargs)

    def message(local_id, local_type, content, is_group, *args, **kwargs):
        sender, text = original_text(local_id, local_type, content, is_group, *args, **kwargs)
        base = messages._split_msg_type(local_type)[0]
        # --media 要的是上游解析出的文件路径，不覆盖
        if base in MEDIA_TYPES and not kwargs.get("resolve_media"):
            try:
                better = format_media(base, messages._parse_message_content(content, local_type, is_group)[1])
            except Exception:
                better = None
            text = better or text
        return sender, text

    messages._format_app_message_text = card
    messages._format_message_text = message
    messages._XML_PARSE_MAX_LEN = MAX_XML


def install_contacts(contacts) -> None:
    """上游按通讯录把会话名解析成 username；文件传输助手、企业微信会话常常不在通讯录里，解析不到时兜底。"""
    original = contacts.resolve_username

    def resolve(chat_name, *args, **kwargs):
        return (original(chat_name, *args, **kwargs) or CHAT_ALIASES.get(chat_name)
                or (chat_name if WORK_CHAT.fullmatch(chat_name or "") else None))

    contacts.resolve_username = resolve


def install_media(messages, msg_dir, hardlink_db=lambda: None) -> None:
    """图片、视频消息末尾附上 ⟦img:…⟧ / ⟦video:…⟧。文件名优先用 packed_info_data 里的 md5，
    再试消息 XML 里的 md5；磁盘上找不到就附 ⟦absent:img⟧ 这样的标记，控制台提示还没下载到本机
    （本机核对过：找不到的都是 packed 里有文件名、磁盘上没这个文件，也就是微信还没下载）。
    表情附 ⟦sticker:…⟧，里面是 XML 里的 CDN 地址（见 wechat_media.sticker_token）；
    视频号附 ⟦finder:…⟧：本机缓存的封面和 XML 里的封面地址（见 wechat_media.finder_token），视频本身放不了；
    文件附 ⟦file:年-月/文件名⟧，本机没有就附 ⟦absent:file⟧；语音附 ⟦voice:server_id⟧，播放时再去 media_N.db 取。
    找文件按三步：消息当月前后 → 这个会话的所有月份 → hardlink.db（见 wechat_media 开头）。
    msg_dir() 给出 <账号目录>/msg，hardlink_db() 给出解密后的 hardlink.db 路径；
    都要等命令行解析完配置才知道，所以第一次用到时才取。"""
    conns, dirs, links = {}, [], []

    def column(ctx, name, local_id):
        """同一条消息在消息表里的另一列（上游查询没取）；表名先过上游的白名单。"""
        table = ctx.get("table_name") or ""
        if not ctx.get("db_path") or not messages._is_safe_msg_table_name(table):
            return None
        try:
            conn = conns.get(ctx["db_path"]) or conns.setdefault(ctx["db_path"], sqlite3.connect(ctx["db_path"]))
            got = conn.execute(f"SELECT {name} FROM [{table}] WHERE local_id = ?", (local_id,)).fetchone()
        except sqlite3.Error:
            return None
        return got[0] if got else None

    def msg():
        dirs[:] = dirs or [msg_dir()]
        return dirs[0]

    def hardlink(kind, md5s):
        """hardlink.db 里按 md5 查 (文件名, dir1, dir2)；表结构对不上就当没有。
        md5 列是文件内容的 md5（消息 XML 里那个），文件名开头是 packed_info_data 里那个，两边都比；
        dir1/dir2 是 dir2id 的行号，指向会话 md5 或「年-月」。"""
        if not links:
            try:
                path = hardlink_db()
                links.append(sqlite3.connect(path) if path else None)
            except Exception:  # 解密失败、读不到都只是少一条退路，只试一次
                links.append(None)
        if not links[0]:
            return None
        for table in wechat_media.HARDLINK_TABLES[kind]:
            for md5 in dict.fromkeys(md5s):
                try:
                    rows = links[0].execute(
                        f"SELECT f.file_name, d1.username, d2.username FROM {table} f "
                        "LEFT JOIN dir2id d1 ON d1.rowid = f.dir1 LEFT JOIN dir2id d2 ON d2.rowid = f.dir2 "
                        "WHERE f.md5 = ? OR substr(f.file_name, 1, 32) = ?", (md5, md5)).fetchall()
                except sqlite3.Error:
                    break  # 没有这张表，试下一个版本
                for row in rows:
                    found = wechat_media.from_hardlink(msg(), kind, *row)
                    if found:
                        return found
        return None

    def find(kind, steps):
        """依次试每一步，记下是哪一步找到的。"""
        for route, step in steps:
            found = step()
            if found:
                ROUTES[f"{kind}:{route}"] += 1
                return found
        ROUTES[f"{kind}:没找到"] += 1
        return None

    def mark(row, ctx) -> str:
        base = row[1] & 0xFFFFFFFF
        content = messages.decompress_content(row[4], row[5]) or ""
        if base == 47:
            token = wechat_media.sticker_token(content)
            return f" ⟦sticker:{token}⟧" if token else ""
        if base == 34:
            sid = column(ctx, "server_id", row[0])
            return f" ⟦voice:{sid}⟧" if type(sid) is int and sid else ""
        xml_md5s = [a or b for a, b in XML_MD5.findall(content)]
        if base == 49:
            root = _parse(content)
            app = root.find(".//appmsg") if root is not None else None
            app_type = (app.findtext("type") or "").strip() if app is not None else ""
            if app_type == "51" and msg():
                media = app.find("finderFeed/mediaList/media")
                urls = [(media.findtext(f) or "").strip() for f in ("coverUrl", "thumbUrl")] if media is not None else []
                chat = hashlib.md5(ctx["username"].encode()).hexdigest()
                token = wechat_media.finder_token(msg(), chat, row[0], row[2], urls)
                local = wechat_media.finder_thumb(msg(), chat, row[0], row[2]).is_file()
                ROUTES["finder:" + ("本机" if local else "网上" if token else "没找到")] += 1
                return f" ⟦finder:{token}⟧" if token else ""
            if app_type != "6" or not msg():
                return ""
            title = app.findtext("title") or ""
            token = find("file", [
                ("当月", lambda: wechat_media.file_token(msg(), row[2], title)),
                ("其他月份", lambda: wechat_media.file_token(msg(), row[2], title, all_months=True)),
                ("hardlink", lambda: hardlink("file", xml_md5s)),
            ])
            return f" ⟦file:{token}⟧" if token else " ⟦absent:file⟧"
        kind = MEDIA_KINDS.get(base)
        if not kind or not msg():
            return ""
        blob = column(ctx, "packed_info_data", row[0]) or b""
        md5s = [m.decode() for m in MD5_BYTES.findall(blob.encode() if isinstance(blob, str) else blob)] + xml_md5s
        rel = find(kind, [
            ("当月", lambda: wechat_media.locate(msg(), ctx["username"], row[2], md5s, kind)),
            ("其他月份", lambda: wechat_media.locate(msg(), ctx["username"], row[2], md5s, kind, all_months=True)),
            ("hardlink", lambda: hardlink(kind, md5s)),
        ])
        if not rel and len(MISSES) < 200:
            MISSES.append({"kind": kind, "chat": hashlib.md5(ctx["username"].encode()).hexdigest(), "ts": row[2],
                           "local_id": row[0], "server_id": column(ctx, "server_id", row[0]), "md5s": md5s})
        return f" ⟦{kind}:{rel}⟧" if rel else f" ⟦absent:{kind}⟧"

    def wrap(build):
        def wrapped(row, ctx, *args, **kwargs):
            entry = build(row, ctx, *args, **kwargs)
            if entry:
                try:
                    tag = mark(row, ctx)
                except Exception:
                    tag = ""
                entry = (entry[0], entry[1] + tag) if tag else entry
            return entry
        return wrapped

    messages._build_history_line = wrap(messages._build_history_line)
    messages._build_search_entry = wrap(messages._build_search_entry)


def voice(server_id: str) -> int:
    """控制台播放语音用：按消息 server_id 从 message/media_N.db 的 VoiceInfo 取出 SILK，转成 WAV 写到标准输出。
    退出码 0 成功，3 本机没有这条语音，4 没装解码库（silk-python）。"""
    from wechat_cli.core.context import AppContext
    if not wechat_media.VOICE_ID.fullmatch(server_id):
        return 3
    app = AppContext(os.environ.get("WECHAT_CLI_CONFIG"))
    for rel in sorted(k for k in app.all_keys if re.fullmatch(r"message/media_\d+\.db", k.replace("\\", "/"))):
        path = app.cache.get(rel)
        if not path:
            continue
        try:
            conn = sqlite3.connect(path)
            row = conn.execute("SELECT voice_data FROM VoiceInfo WHERE svr_id = ?", (int(server_id),)).fetchone()
            conn.close()
        except sqlite3.Error:
            continue
        if row and row[0]:
            try:
                wav = wechat_media.silk_to_wav(bytes(row[0]))
            except ImportError:
                return 4
            except Exception:
                return 3
            sys.stdout.buffer.write(wav)
            return 0
    return 3


def main() -> None:
    # 项目根目录有个同名的 wechat_cli.py（前哨上传），要先把根目录挤出导入路径，才能导入真正的 wechat_cli 包
    here = Path(__file__).resolve().parent
    sys.path[:] = [p for p in sys.path if Path(p or os.getcwd()).resolve() != here]
    from wechat_cli.core import contacts, messages
    from wechat_cli.main import cli
    install(messages)
    install_contacts(contacts)
    if sys.argv[1:2] == ["voice"] and len(sys.argv) == 3:
        sys.exit(voice(sys.argv[2]))
    if os.environ.get("WECHAT_PLUS_MEDIA") == "1":
        import click
        app = lambda: click.get_current_context().obj
        install_media(messages, lambda: wechat_media.msg_dir(app().db_dir),
                      lambda: app().cache.get("hardlink/hardlink.db"))
        if os.environ.get("WECHAT_PLUS_MEDIA_STATS") == "1":
            atexit.register(lambda: print("MEDIA_STATS " + json.dumps(ROUTES, ensure_ascii=False) + "\nMEDIA_MISS "
                                          + json.dumps(MISSES), file=sys.stderr))
    cli(prog_name="wechat-cli")


if __name__ == "__main__":
    main()
