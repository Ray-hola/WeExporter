"""wechat-cli 增强入口：把卡片和媒体消息还原成可读的完整内容。

上游 wechat-cli 0.2.4 格式化类型 49 的卡片时只留标题，原始链接、摘要、来源、文件大小、
合并转发里的每条消息都丢了，有的只剩「[链接/文件]」；语音、视频、位置、名片、撤回则把整段 XML
原样贴在标签后面。这些信息其实都在消息的 XML 里。

这里不改 vendor/ 里的原样源码，而是运行时替换 wechat_cli.core.messages 里的
_format_app_message_text 和 _format_message_text，再照常进入 wechat-cli 的命令行。只能用于 Python 版 wechat-cli（项目 .venv）；npm 的编译版没法替换。
控制台查询历史时（环境变量 WECHAT_PLUS_MEDIA=1）还会替换 _build_history_line 和 _build_search_entry，
在图片、视频、表情消息末尾附一个 ⟦img:相对路径⟧ 之类的标记，控制台据此显示缩略图；导出和监控转发不带这个标记。
WECHAT_PLUS_JSON=1 时每条消息换成结构化记录（build_record，格式见 docs/message-json.md），监控、/api/messages、导出 JSON 用。
升级 wechat-cli 时要核对这几个内部函数名和参数是否还在。
"""
from __future__ import annotations

import atexit
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import threading
import xml.etree.ElementTree as ET

import wechat_fastdb
import wechat_media
import wechat_pipeline
from wechat_records import taipei_iso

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


_tls = threading.local()
_HARDLINK_LOCK = threading.Lock()
_HARDLINK_CACHE: dict[tuple[str, str], tuple[tuple[int, int], dict[str, list[tuple[str, str, str]]]]] = {}


def _clean(text, limit: int = 0) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[:limit] + "…" if limit and len(text) > limit else text


def _parse(content: str):
    if not content or len(content) > MAX_XML:
        return None
    start = content.find("<")
    if start < 0:
        return None
    xml_str = content[start:] if start else content
    cache = getattr(_tls, "xml_cache", None)
    if cache is None:
        cache = _tls.xml_cache = {}
    elif xml_str in cache:
        return cache[xml_str]
    if len(cache) >= 8:
        cache.clear()
    if UNSAFE.search(xml_str):
        cache[xml_str] = None
        return None
    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError:
        root = None
    cache[xml_str] = root
    return root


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


# ---------- 结构化记录（WECHAT_PLUS_JSON=1）：每条消息一个 JSON 对象，字段说明见 docs/message-json.md ----------

SCHEMA = "wechat-message/1"
BASE_TYPES = {1: "text", 3: "image", 34: "voice", 42: "contact", 43: "video", 47: "emoji", 48: "location",
              50: "call", 10000: "system"}
CARD_TYPES = {5: "link", 4: "link", 3: "music", 6: "file", 74: "file", 19: "chat_record", 57: "quote",
              33: "miniprogram", 36: "miniprogram", 44: "miniprogram", 51: "channels", 63: "channels_live",
              2000: "transfer", 2001: "red_packet", 24: "note", 53: "solitaire", 87: "group_notice", 62: "pat",
              17: "location_share", 8: "emoji", 2: "image"}
RECORD_ITEM_TYPES = {"1": "text", "2": "image", "3": "voice", "4": "video", "5": "link", "6": "location",
                     "8": "file", "15": "video", "17": "chat_record"}
MEDIA_NAMES = {"img": "image", "video": "video", "file": "file", "voice": "voice", "sticker": "emoji", "finder": "cover"}
CHANNELS_URL = re.compile(r"^https?://(?:weixin\.qq\.com/sph/|channels\.weixin\.qq\.com/)")
YUANBAO_REPLY = re.compile(r"^https://yb\.tencent\.com/wx/ct/f/")  # 微信里转发给「元宝」后它回的链接，见 wechat_yuanbao.reply_page


def _float(raw):
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _card_fields(kind: int, app, root) -> dict:
    """卡片消息（类型 49）里各类的字段。"""
    title = _clean(app.findtext("title"))
    if kind in (3, 4, 5) or kind not in CARD_TYPES:
        out = {"title": title, "description": _clean(app.findtext("des")), "url": (app.findtext("url") or "").strip(),
               "source": _clean(app.findtext("sourcedisplayname") or app.findtext(".//mmreader/category/name")
                                or app.findtext("appinfo/appname"))}
        # 缩略图：先 thumburl；没有或不合规就取 appmsg 下任何层级的 coverpicimageurl（真库里多数链接卡片只有它，thumburl 只有一成）。
        # 两个都要过 sticker_allowed：页面经 /api/media?k=thumb 代取，只认腾讯的域名；别的不写
        for tag in ("thumburl", ".//coverpicimageurl"):
            thumb = (app.findtext(tag) or "").strip()
            if thumb and wechat_media.sticker_allowed(thumb):
                out["thumb_url"] = thumb
                break
        return out
    if kind in (6, 74):
        return {"name": title, "size": _int(app.findtext("appattach/totallen")),
                "ext": _clean(app.findtext("appattach/fileext"))}
    if kind == 19:
        rec = _parse(app.findtext("recorditem") or "")
        items = rec.findall(".//datalist/dataitem") if rec is not None else []
        out = []
        for item in items[:RECORD_MAX]:
            dtype = item.get("datatype", "")
            entry = {"sender": _clean(item.findtext("sourcename")), "time": _clean(item.findtext("sourcetime")),
                     "type": RECORD_ITEM_TYPES.get(dtype, "unknown"),
                     "text": _clean(item.findtext("datadesc") or item.findtext("datatitle"), RECORD_TEXT_MAX)}
            url = (item.findtext(".//link") or item.findtext(".//weburlitem/link") or "").strip()
            if url:
                entry["url"] = url
            out.append(entry)
        return {"title": title, "count": len(items), "items": out}
    if kind == 57:
        ref = app.find(".//refermsg")
        quoted = {}
        if ref is not None:
            ref_type = _int(ref.findtext("type"))
            content = ref.findtext("content") or ""
            quoted = {"sender": _clean(ref.findtext("displayname")),
                      "sender_id": _clean(ref.findtext("chatusr") or ref.findtext("fromusr")),
                      "server_id": _clean(ref.findtext("svrid")), "type": BASE_TYPES.get(ref_type, "card" if ref_type == 49 else "unknown"),
                      "text": ((format_card(content) or "[卡片]").split("\n")[0] if ref_type == 49 else _clean(content, DESC_MAX))}
        return {"reply": title, "quoted": quoted}
    if kind in (33, 36, 44):
        return {"title": title, "app_name": _clean(app.findtext("sourcedisplayname") or app.findtext("weappinfo/appname")),
                "app_id": _clean(app.findtext("weappinfo/appid")), "page_path": _clean(app.findtext("weappinfo/pagepath")),
                "url": (app.findtext("url") or "").strip()}
    if kind == 51:
        feed = app.find("finderFeed")
        if feed is None:
            return {"description": title}
        media = feed.find("mediaList/media")
        images = media is not None and (media.findtext("mediaType") or "").strip() == "2"
        out = {"author": _clean(feed.findtext("nickname")), "author_id": _clean(feed.findtext("username")),
               "description": _clean(feed.findtext("desc")), "object_id": _clean(feed.findtext("objectId")),
               "nonce_id": _clean(feed.findtext("objectNonceId")), "media_type": "images" if images else "video"}
        if images:
            out["image_count"] = _int(feed.findtext("mediaCount"))
        elif media is not None:
            out["duration"] = _int(media.findtext("videoPlayDuration"))
        if media is not None:
            out["cover_url"] = (media.findtext("coverUrl") or media.findtext("thumbUrl") or "").strip()
        return out
    if kind == 63:
        live = app.find("finderLive")
        return {"author": _clean(live.findtext("nickname")) if live is not None else "",
                "author_id": _clean(live.findtext("username")) if live is not None else "",
                "description": _clean(live.findtext("desc")) if live is not None else title}
    if kind in (2000, 2001):
        pay = app.find("wcpayinfo")
        if pay is None:
            return {}
        if kind == 2001:
            return {"wish": _clean(pay.findtext("sendertitle") or pay.findtext("receivertitle")) or title}
        return {"status": TRANSFER.get((pay.findtext("paysubtype") or "").strip(), "转账"),
                "amount": _clean(pay.findtext("feedesc")), "memo": _clean(pay.findtext("pay_memo")),
                "transfer_id": _clean(pay.findtext("transferid"))}
    if kind == 24:
        return {"title": title, "description": _clean(app.findtext("des"))}
    if kind == 53:
        return {"title": (app.findtext("title") or "").strip()}
    if kind == 87:
        return {"text": (app.findtext(".//textannouncement") or root.findtext(".//textannouncement") or title).strip()}
    return {}


def structure(base: int, sub: int, body: str) -> tuple:
    """(标准类型名, 这一类的字段, 卡片子类型)。body 是去掉群聊发送者前缀后的消息内容（文本或 XML）。"""
    if base == 1:
        return "text", {}, 0
    root = _parse(body) if body and not UNSAFE.search(body) else None
    if base == 49:
        app = None if root is None else root if root.tag == "appmsg" else root.find(".//appmsg")
        if app is None:
            return "card", {}, sub
        kind = _int(app.findtext("type")) or sub
        return CARD_TYPES.get(kind, "card"), _card_fields(kind, app, root), kind
    if base == 10002:
        sys_msg = None if root is None else root if root.tag == "sysmsg" else root.find(".//sysmsg")
        kind = sys_msg.get("type") if sys_msg is not None else ""
        if kind == "revokemsg":
            return "revoke", {"text": _clean(root.findtext(".//replacemsg"))}, 0
        return ("pat" if kind == "pat" else "system"), {}, 0
    name, detail = BASE_TYPES.get(base, "unknown"), {}
    if root is None:
        return name, detail, 0
    if base == 3:
        img = root.find(".//img")
        if img is not None:
            detail = {"size": max(_int(img.get("hdlength")), _int(img.get("length")))}
    elif base == 34:
        voice, trans = root.find(".//voicemsg"), root.find(".//voicetrans")
        detail = {"duration": round(_int(voice.get("voicelength")) / 1000) if voice is not None else 0,
                  "transcript": _clean(trans.get("transtext")) if trans is not None else ""}
    elif base == 43:
        video = root.find(".//videomsg")
        if video is not None:
            detail = {"duration": _int(video.get("playlength")), "size": _int(video.get("length"))}
    elif base == 48:
        loc = root.find(".//location")
        if loc is not None:  # 微信的 x 是纬度、y 是经度
            detail = {"name": _clean(loc.get("poiname")), "label": _clean(loc.get("label")),
                      "latitude": _float(loc.get("x")), "longitude": _float(loc.get("y"))}
    elif base == 42:
        card = root if root.get("username") else root.find(".//*[@username]")
        if card is not None:
            user = card.get("username") or ""
            detail = {"name": _clean(card.get("nickname")), "alias": _clean(card.get("alias")), "username": user,
                      "official": user.startswith("gh_")}
    return name, detail, 0


# 缩略图宽高在消息 XML 里的位置：基础类型 → (元素路径, 宽高放在属性还是子元素文字里, 宽的名字, 高的名字)。
# 四条路径都在 2026-12-18 的真微信库上核实过（每类最新的 50 条、视频号 80 条，九成以上有正整数宽高，见 spec 4.3）；微信改了写法只改这一张表。
DIM_SOURCES = {
    3: (".//img", "attr", "cdnthumbwidth", "cdnthumbheight"),  # 图片
    43: (".//videomsg", "attr", "cdnthumbwidth", "cdnthumbheight"),  # 视频
    47: (".//emoji", "attr", "width", "height"),  # 表情
    49: (".//finderFeed/mediaList/media", "text", "width", "height"),  # 视频号封面（第一个 media）
}
DIM_VALUE = re.compile(r"[0-9]{1,5}")
DIM_MAX = 10000


def media_dims(base: int, body: str):
    """图片、视频、表情、视频号封面的缩略图宽高 (宽, 高)，页面据此先定好框；读不到、不合法（不是 1–10000 的整数）、
    XML 不安全都是 None，从不抛。逐条消息都会调，只解析一次（_parse 有缓存，structure 刚解析过同一段）。"""
    source = DIM_SOURCES.get(base)
    if source is None or not body or UNSAFE.search(body):
        return None
    try:
        root = _parse(body)
        node = None if root is None else root.find(source[0])
        if node is None:
            return None
        get = node.get if source[1] == "attr" else node.findtext
        dims = [(get(name) or "").strip() for name in source[2:]]
    except Exception:
        return None
    if not all(DIM_VALUE.fullmatch(d) and 1 <= int(d) <= DIM_MAX for d in dims):
        return None
    return int(dims[0]), int(dims[1])


def links_of(detail: dict, text: str) -> list:
    """卡片里的链接、合并转发里的链接、正文里的链接；公众号文章去掉跟踪参数，同一个只留一次。"""
    found = {}

    def add(url, source, title=""):
        url = (url or "").strip().replace("&amp;", "&")
        if not re.match(r"https?://", url) or "..." in url or "…" in url:  # 截断的链接，先于去掉结尾标点判断
            return
        url = url.rstrip(".,;:!?)]}'\"")
        article = wechat_pipeline.article_links(url)
        key = article[0] if article else url
        if key not in found:
            kind = ("article" if article else "channels" if CHANNELS_URL.match(url)
                    else "yuanbao" if YUANBAO_REPLY.match(url) else "web")
            found[key] = {"url": key, "kind": kind, "from": source, **({"title": title} if title else {})}

    add(detail.get("url"), "card", detail.get("title", ""))
    for item in detail.get("items") or []:
        add(item.get("url"), "chat_record", item.get("text", ""))
    for url in wechat_pipeline.URL.findall(text or ""):
        add(url, "text")
    return list(found.values())


def _chat_kind(ctx) -> str:
    user = ctx.get("username") or ""
    if ctx.get("is_group"):
        return "group"
    if user.startswith("gh_"):
        return "official"
    if user == "filehelper":
        return "filehelper"
    return "work" if WORK_CHAT.fullmatch(user) else "private"


def build_record(messages, row, ctx, names, id_to_username, display_name_fn, line: str = "", media=None, server_id=None,
                 _preformatted=None) -> dict:
    """一条消息 → 结构化记录。以下划线开头的字段只给控制台内部用（原样的那一行、媒体的本机位置），对外输出前去掉。"""
    local_id, local_type, create_time, real_sender_id, raw, ct = row[:6]
    content = messages.decompress_content(raw, ct) or ""
    base, sub = messages._split_msg_type(local_type)
    if _preformatted is not None:
        from_content, text = _preformatted
    else:
        from_content, text = messages._format_message_text(local_id, local_type, content, ctx["is_group"], ctx["username"],
                                                           ctx["display_name"], names, display_name_fn, create_time_ts=create_time)
    sender_id = id_to_username.get(real_sender_id, "")
    if ctx["is_group"] and (not sender_id or sender_id == ctx["username"]):
        sender_id = from_content or ""
    body = messages._parse_message_content(content, local_type, ctx["is_group"])[1]
    try:
        kind, detail, card = structure(base, sub, body)
    except Exception:
        kind, detail, card = "unknown", {}, 0
    record = {
        "schema": SCHEMA,
        "id": f"{ctx['username']}:{local_id}",
        "server_id": str(server_id) if server_id else "",
        "chat": {"id": ctx["username"], "name": ctx["display_name"], "kind": _chat_kind(ctx)},
        "sender": {"id": sender_id, "name": messages._resolve_sender_label(
            real_sender_id, from_content, ctx["is_group"], ctx["username"], ctx["display_name"], names, id_to_username,
            display_name_fn)},
        "time": taipei_iso(create_time),  # 给人看的时间一律台北时间；以 timestamp 为准
        "timestamp": create_time,
        "type": kind,
        "text": text or "",
        "links": links_of(detail, text if kind in ("text", "quote", "link", "music", "note") else ""),
        "wechat_type": base,
        "wechat_subtype": card,
        "_line": line,
    }
    if detail:
        record[kind] = detail
    if media:
        record["media"] = {"kind": MEDIA_NAMES.get(media["k"], media["k"]), "available": bool(media["p"]), "_ref": media}
        dims = media_dims(base, body)
        if dims:
            record["media"]["width"], record["media"]["height"] = dims
    return record


def install(messages) -> None:
    """替换上游的卡片和媒体格式化；新格式化认不出或出错时回到上游原逻辑。"""
    if getattr(messages, "_weexporter_installed", False):
        return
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
        _tls.last_fmt = (local_id, kwargs.get("create_time_ts", 0), bool(kwargs.get("resolve_media")), sender, text)
        return sender, text

    messages._format_app_message_text = card
    messages._format_message_text = message
    messages._XML_PARSE_MAX_LEN = MAX_XML
    messages._weexporter_installed = True


def install_contacts(contacts) -> None:
    """上游按通讯录把会话名解析成 username；文件传输助手、企业微信会话常常不在通讯录里，解析不到时兜底。"""
    if getattr(contacts, "_weexporter_installed", False):
        return
    original = contacts.resolve_username

    def resolve(chat_name, *args, **kwargs):
        return (original(chat_name, *args, **kwargs) or CHAT_ALIASES.get(chat_name)
                or (chat_name if WORK_CHAT.fullmatch(chat_name or "") else None))

    contacts.resolve_username = resolve
    contacts._weexporter_installed = True


def _load_hardlink_index(hl_path: str, kind: str) -> dict[str, list[tuple[str, str, str]]] | None:
    """按 (hardlink.db 路径, mtime_ns, size) 缓存单表扫描构建的 O(1) 哈希索引，取代逐条无索引全表扫描。"""
    if not hl_path:
        return None
    try:
        st = os.stat(hl_path)
    except OSError:
        return None
    sig = (st.st_mtime_ns, st.st_size)
    cache_key = (hl_path, kind)
    with _HARDLINK_LOCK:
        cached = _HARDLINK_CACHE.get(cache_key)
        if cached is not None and cached[0] == sig:
            return cached[1]
    index: dict[str, list[tuple[str, str, str]]] = {}
    conn = None
    try:
        conn = sqlite3.connect(hl_path)
        try:
            dir_map = {rowid: (uname or "") for rowid, uname in conn.execute("SELECT rowid, username FROM dir2id").fetchall()}
        except sqlite3.Error:
            dir_map = {}
        for table in wechat_media.HARDLINK_TABLES[kind]:
            try:
                rows = conn.execute(f"SELECT md5, file_name, dir1, dir2 FROM {table}").fetchall()
            except sqlite3.Error:
                continue
            for r_md5, fname, d1_id, d2_id in rows:
                fname_s = fname or ""
                entry = (fname_s, dir_map.get(d1_id, ""), dir_map.get(d2_id, ""))
                if r_md5:
                    index.setdefault(r_md5, []).append(entry)
                prefix = fname_s[:32]
                if len(prefix) == 32 and prefix != r_md5:
                    index.setdefault(prefix, []).append(entry)
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
    with _HARDLINK_LOCK:
        if len(_HARDLINK_CACHE) > 24:
            _HARDLINK_CACHE.clear()
        _HARDLINK_CACHE[cache_key] = (sig, index)
    return index


def install_media(messages, msg_dir, hardlink_db=lambda: None, structured: bool = False, mode_getter=None) -> None:
    """图片、视频消息末尾附上 ⟦img:…⟧ / ⟦video:…⟧。文件名优先用 packed_info_data 里的 md5，
    再试消息 XML 里的 md5；磁盘上找不到就附 ⟦absent:img⟧ 这样的标记，控制台提示还没下载到本机
    （本机核对过：找不到的都是 packed 里有文件名、磁盘上没这个文件，也就是微信还没下载）。
    表情附 ⟦sticker:…⟧，里面是 XML 里的 CDN 地址（见 wechat_media.sticker_token）；
    视频号附 ⟦finder:…⟧：本机缓存的封面和 XML 里的封面地址（见 wechat_media.finder_token），视频本身放不了；
    文件附 ⟦file:年-月/文件名⟧，本机没有就附 ⟦absent:file⟧；语音附 ⟦voice:server_id⟧，播放时再去 media_N.db 取。
    找文件按三步：消息当月前后 → 这个会话的所有月份 → hardlink.db（见 wechat_media 开头）。
    msg_dir() 给出 <账号目录>/msg，hardlink_db() 给出解密后的 hardlink.db 路径；
    都要等命令行解析完配置才知道，所以第一次用到时才取。
    structured=True（WECHAT_PLUS_JSON=1）时不加标记，每条消息换成 build_record 的结构化记录。"""
    orig = getattr(messages, "_weexporter_media_orig", None)
    if orig is None:
        orig = (
            messages._build_history_line,
            messages._build_search_entry,
            getattr(messages, "_query_messages", None),
            getattr(messages, "_build_message_filters", None),
        )
        messages._weexporter_media_orig = orig
    orig_history, orig_search, orig_query, orig_filters = orig

    conns, dirs, hl_resolved = {}, [], []

    if orig_query is not None and orig_filters is not None:
        def query_messages_8col(conn, table_name, start_ts=None, end_ts=None, keyword="", limit=20, offset=0, msg_type_filter=None):
            if not messages._is_safe_msg_table_name(table_name):
                raise ValueError(f"非法消息表名: {table_name}")
            clauses, params = orig_filters(start_ts, end_ts, keyword, msg_type_filter)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"""
                SELECT local_id, local_type, create_time, real_sender_id, message_content,
                       WCDB_CT_message_content, server_id, packed_info_data
                FROM [{table_name}]
                {where_sql}
                ORDER BY create_time DESC
            """
            try:
                if limit is None:
                    return conn.execute(sql, params).fetchall()
                return conn.execute(sql + "\n                LIMIT ? OFFSET ?", (*params, limit, offset)).fetchall()
            except sqlite3.OperationalError:
                return orig_query(conn, table_name, start_ts=start_ts, end_ts=end_ts, keyword=keyword,
                                  limit=limit, offset=offset, msg_type_filter=msg_type_filter)

        messages._query_messages = query_messages_8col

    def column(ctx, name, local_id):
        """同一条消息在消息表里的另一列（单测直接传 6 元组时兜底用）；表名先过上游的白名单。"""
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
        if mode_getter is not None:
            return msg_dir()
        dirs[:] = dirs or [msg_dir()]
        return dirs[0]

    def hl_path():
        if mode_getter is not None:
            try:
                return hardlink_db()
            except Exception:
                return None
        if not hl_resolved:
            try:
                hl_resolved.append(hardlink_db())
            except Exception:
                hl_resolved.append(None)
        return hl_resolved[0]

    def hardlink(kind, md5s):
        """hardlink.db 里按 md5 查 (文件名, dir1, dir2)；表结构对不上就当没有。"""
        if not md5s:
            return None
        path = hl_path()
        if not path:
            return None
        index = _load_hardlink_index(str(path), kind)
        if not index:
            return None
        m_dir = msg()
        for md5 in dict.fromkeys(md5s):
            for row in index.get(md5, ()):
                found = wechat_media.from_hardlink(m_dir, kind, *row)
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

    def media_ref(row6, ctx, content: str, has_extra: bool, extra_sid, extra_packed):
        """这条消息的媒体在本机哪儿：{"k": 控制台 /api/media 的类型, "p": 相对路径或标记}，文件不在本机时 p 为空；
        不是媒体消息返回 None。"""
        base = row6[1] & 0xFFFFFFFF
        if base == 47:
            token = wechat_media.sticker_token(content)
            return {"k": "sticker", "p": token} if token else None
        if base == 34:
            sid = extra_sid if has_extra else column(ctx, "server_id", row6[0])
            return {"k": "voice", "p": str(sid)} if type(sid) is int and sid else None
        if base == 49:
            root = _parse(content)
            app = root.find(".//appmsg") if root is not None else None
            app_type = (app.findtext("type") or "").strip() if app is not None else ""
            if app_type == "51":
                m_dir = msg()
                if not m_dir:
                    return None
                media = app.find("finderFeed/mediaList/media")
                urls = [(media.findtext(f) or "").strip() for f in ("coverUrl", "thumbUrl")] if media is not None else []
                chat = hashlib.md5(ctx["username"].encode()).hexdigest()
                token = wechat_media.finder_token(m_dir, chat, row6[0], row6[2], urls)
                local = wechat_media.finder_thumb(m_dir, chat, row6[0], row6[2]).is_file()
                ROUTES["finder:" + ("本机" if local else "网上" if token else "没找到")] += 1
                return {"k": "finder", "p": token} if token else None
            if app_type != "6":
                return None
            m_dir = msg()
            if not m_dir:
                return None
            xml_md5s = [a or b for a, b in XML_MD5.findall(content)]
            title = app.findtext("title") or ""
            token = find("file", [
                ("当月", lambda: wechat_media.file_token(m_dir, row6[2], title)),
                ("其他月份", lambda: wechat_media.file_token(m_dir, row6[2], title, all_months=True)),
                ("hardlink", lambda: hardlink("file", xml_md5s)),
            ])
            return {"k": "file", "p": token or ""}
        kind = MEDIA_KINDS.get(base)
        if not kind:
            return None
        m_dir = msg()
        if not m_dir:
            return None
        xml_md5s = [a or b for a, b in XML_MD5.findall(content)]
        blob = (extra_packed if has_extra else column(ctx, "packed_info_data", row6[0])) or b""
        md5s = [m.decode() for m in MD5_BYTES.findall(blob.encode() if isinstance(blob, str) else blob)] + xml_md5s
        rel = find(kind, [
            ("当月", lambda: wechat_media.locate(m_dir, ctx["username"], row6[2], md5s, kind)),
            ("其他月份", lambda: wechat_media.locate(m_dir, ctx["username"], row6[2], md5s, kind, all_months=True)),
            ("hardlink", lambda: hardlink(kind, md5s)),
        ])
        if not rel and len(MISSES) < 200:
            sid = extra_sid if has_extra else column(ctx, "server_id", row6[0])
            MISSES.append({"kind": kind, "chat": hashlib.md5(ctx["username"].encode()).hexdigest(), "ts": row6[2],
                           "local_id": row6[0], "server_id": sid, "md5s": md5s})
        return {"k": kind, "p": rel or ""}

    def wrap(build):
        def wrapped(row, ctx, *args, **kwargs):
            cur_mode = mode_getter() if mode_getter is not None else ("records" if structured else "media")
            has_extra = len(row) >= 8
            extra_sid = row[6] if has_extra else None
            extra_packed = row[7] if has_extra else None
            dec = messages.decompress_content(row[4], row[5])
            row6 = (row[0], row[1], row[2], row[3], dec, 0)
            if cur_mode == "plain":
                return build(row6, ctx, *args, **kwargs)
            _tls.last_fmt = None
            entry = build(row6, ctx, *args, **kwargs)
            if not entry:
                return entry
            try:
                ref = media_ref(row6, ctx, dec or "", has_extra, extra_sid, extra_packed)
            except Exception:
                ref = None
            if cur_mode == "records":
                try:
                    lf = getattr(_tls, "last_fmt", None)
                    prefmt = lf[3:] if (lf and lf[:3] == (row6[0], row6[2], False)) else None
                    sid = extra_sid if has_extra else column(ctx, "server_id", row6[0])
                    return entry[0], build_record(messages, row6, ctx, *args[:3], line=entry[1], media=ref,
                                                  server_id=sid, _preformatted=prefmt)
                except Exception as e:  # 认不出的也要给一条记录，不能让整页失败
                    return entry[0], {"schema": SCHEMA, "id": f"{ctx.get('username')}:{row6[0]}", "timestamp": entry[0],
                                      "type": "unknown", "text": entry[1], "error": type(e).__name__, "_line": entry[1]}
            return (entry[0], entry[1] + media_tag(ref)) if ref else entry
        return wrapped

    messages._build_history_line = wrap(orig_history)
    messages._build_search_entry = wrap(orig_search)


def media_tag(ref) -> str:
    """控制台显示用的标记：⟦img:相对路径⟧，文件不在本机时 ⟦absent:img⟧。"""
    return f" ⟦{ref['k']}:{ref['p']}⟧" if ref["p"] else f" ⟦absent:{ref['k']}⟧"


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
    # 防根目录残留旧版 wechat_cli.py（现名 weexporter_cli.py）遮住上游 wechat_cli 包：先把根目录挤出导入路径
    here = Path(__file__).resolve().parent
    sys.path[:] = [p for p in sys.path if Path(p or os.getcwd()).resolve() != here]
    from wechat_cli.core import contacts, context, db_cache, messages
    from wechat_cli.main import cli
    wechat_fastdb.install_fastdb(db_cache, context)
    install(messages)
    install_contacts(contacts)
    if sys.argv[1:2] == ["voice"] and len(sys.argv) == 3:
        sys.exit(voice(sys.argv[2]))
    structured = os.environ.get("WECHAT_PLUS_JSON") == "1"
    if structured or os.environ.get("WECHAT_PLUS_MEDIA") == "1":
        import click
        app = lambda: click.get_current_context().obj
        install_media(messages, lambda: wechat_media.msg_dir(app().db_dir),
                      lambda: app().cache.get("hardlink/hardlink.db"), structured)
        if os.environ.get("WECHAT_PLUS_MEDIA_STATS") == "1":
            atexit.register(lambda: print("MEDIA_STATS " + json.dumps(ROUTES, ensure_ascii=False) + "\nMEDIA_MISS "
                                          + json.dumps(MISSES), file=sys.stderr))
    cli(prog_name="wechat-cli")


if __name__ == "__main__":
    main()
