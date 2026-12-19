"""联系人目录：读本机解开的微信 contact.db、head_image.db（只读），给控制台的联系人页、名片和真头像用。
只用标准库，不 import 上游 wechat_cli；库文件的路径由调用方给（wechat_pipeline.wechat_db 解开的那份）。

微信库的结构各版本不一定一样：下面「规则」那一块是这个模块里唯一写死库结构和分类的地方，别处不再出现列名和判断。
规则按 2026-12-18 在真库上的只读探测写（spec 第 12 节、6.1 的「分类规则」）；以后库的结构变了只改这一块
（和 tests/wechat_fixtures.py 里造假库的结构）。读 contact 表时列名集合取自 PRAGMA table_info，库里没有的列按空串。
"""
from __future__ import annotations

from contextlib import closing
import sqlite3
from urllib.parse import quote

import wechat_media

# ======== 规则（真库探测核实过，见 spec 6.1）========
# 列表分几段，按这个顺序排
KINDS = ("group", "official", "openim", "friend")
# 这些 username 不是联系人，是微信自带的系统号，不列。前 8 个是真库里有的；后 4 个（tmessage 起）这个库里没有，
# 但发行版跑在别人的库上，别人的库里可能有，留着
SYSTEM = frozenset({"filehelper", "weixin", "fmessage", "medianote", "floatbottle", "qmessage", "qqmail", "notifymessage",
                    "tmessage", "newsapp", "qqsafe", "mphelper"})
# contact.local_type：前后缀对了还要 local_type 对才收。群 2（0、3 的是已退出的群）、公众号 1（0、4 的是取消关注的）、
# 企业微信 5（6 的是只在企业微信群里见过的人，这条是按数据形态推断的）、好友 1（群里只见过的陌生人是 3）
GROUP_LOCAL_TYPE, OFFICIAL_LOCAL_TYPE, OPENIM_LOCAL_TYPE, FRIEND_LOCAL_TYPE = 2, 1, 5, 1
# contact 表读这些列（缺的按空串）。备注 remark、昵称 nick_name、自定义微信号 alias、description（签名的备用，见 signature_of）、
# extra_buffer（BLOB，protobuf，第 4 号字段多半是个性签名（推断，没看内容核对），只对好友用，见 detail）；
# 拼音：名字取的是备注就用 remark_ 开头的两列（全拼 remark_quan_pin、首字母串 remark_pin_yin_initial），否则用昵称的两列（quan_pin、pin_yin_initial）
CONTACT_COLS = ("username", "local_type", "verify_flag", "remark", "nick_name", "alias", "description", "extra_buffer",
                "quan_pin", "pin_yin_initial", "remark_quan_pin", "remark_pin_yin_initial")
# 两个库在微信 db_storage 里的相对位置（和 all_keys.json 里的键一致）
CONTACT_DB, HEAD_DB = "contact/contact.db", "head_image/head_image.db"
# head_image.db：表 head_image，列 username、image_buffer（见 avatar）；每个 username 只有一行
# 群成员：表 chat_room（id、owner）、chatroom_member（room_id、member_id），id 都是 contact.id（见 _members）
MEMBER_LIMIT = 40  # 群名片上最多给几个成员
SIGNATURE_FIELD = 4  # extra_buffer 最外层 protobuf 里个性签名的字段号


def kind_of(username: str, local_type: int, verify_flag: int) -> str | None:
    """这个 contact 行归哪一段：KINDS 里的一个；陌生人、系统号、已退出的群这类返回 None（不列）。
    先看前后缀（前后缀对了 local_type 不对就是 None，不能掉进后面的好友），再排除系统号，最后好友要 local_type 对且 verify_flag 是 0
    （verify_flag 非 0 的是公众号一类，真库里有 4 个没有 gh_ 前缀的）。"""
    if username.endswith("@chatroom"):
        return "group" if local_type == GROUP_LOCAL_TYPE else None
    if username.startswith("gh_"):
        return "official" if local_type == OFFICIAL_LOCAL_TYPE else None
    if username.endswith("@openim"):
        return "openim" if local_type == OPENIM_LOCAL_TYPE else None
    if username in SYSTEM:
        return None
    return "friend" if local_type == FRIEND_LOCAL_TYPE and verify_flag == 0 else None
# ======== 规则到此为止 ========


def _proto_field(buf: bytes, number: int) -> bytes | None:
    """protobuf 最外层里 number 号字段（长度前缀那种，wire type 2）的字节；只扫最外层，不进嵌套。
    没有、越界、截断、前面遇到没法跳过的类型（group）都是 None，不抛。同一个号出现几次取第一个类型对的。"""
    n, i = len(buf), 0

    def varint(i):  # (值, 下一个位置)；没写完、超过 10 字节是 (None, i)
        value = 0
        for shift in range(0, 70, 7):
            if i >= n:
                return None, i
            b = buf[i]
            i += 1
            value |= (b & 0x7F) << shift
            if not b & 0x80:
                return value, i
        return None, i

    while i < n:
        tag, i = varint(i)
        if tag is None:
            return None
        wire = tag & 7
        if wire == 0:
            value, i = varint(i)
            if value is None:
                return None
        elif wire == 1:
            i += 8
        elif wire == 5:
            i += 4
        elif wire == 2:
            size, i = varint(i)
            if size is None or i + size > n:
                return None
            if tag >> 3 == number:
                return buf[i:i + size]
            i += size
        else:
            return None  # group（3、4）和没定义的类型没法安全跳过
    return None  # 定长字段把 i 推过了 n（截断）也走到这里：循环结束，没有第 number 号字段


def signature_of(extra_buffer) -> str:
    """个性签名：extra_buffer 最外层 protobuf 的第 SIGNATURE_FIELD 号字段，严格 UTF-8、去掉首尾空白后非空、不含控制字符才算
    （多行签名照收：换行、回车、制表符允许；别的 C0 控制字符、DEL、C1 不行，那多半是把嵌套的 protobuf 当成了字符串）；
    没有、坏了、截断、类型不对都是空串（调用方再退到 description）。从不抛。"""
    if not isinstance(extra_buffer, (bytes, bytearray, memoryview)):
        return ""
    raw = _proto_field(bytes(extra_buffer), SIGNATURE_FIELD)
    if raw is None:
        return ""
    try:
        text = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        return ""
    return "" if any((c < " " and c not in "\n\r\t") or "\x7f" <= c < "\xa0" for c in text) else text


def initial_of(pinyin: str, name: str) -> str:
    """列表里的分组字母：拼音首字母是 a–z 就用它的大写；否则名字首字符是 ASCII 字母就用它的大写；都不是给 "#"。"""
    for s in (pinyin, name):
        if s[:1].isascii() and s[:1].isalpha():
            return s[0].upper()
    return "#"


def _open(path: str):
    """只读打开（不会因为文件不在就凭空建一个库）。路径里的空格、# 、? 要转义，URI 才不会被截断。"""
    conn = sqlite3.connect("file:%s?mode=ro" % quote(str(path), safe="/"), uri=True)
    conn.text_factory = lambda b: b.decode("utf-8", "replace")  # 一个名字里有坏字节，不该让整个目录读不出来
    return closing(conn)


def _columns(conn, table: str) -> set:
    """表里有哪些列；表不存在是空集。table 只传本模块写死的表名。"""
    return {r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)}


def _contacts(conn, where: str = "", params=()) -> list:
    """contact 表的行（CONTACT_COLS 的列，缺的是空串或 0）。没有 contact 表或没有 username 列是空列表。"""
    have = _columns(conn, "contact")
    if "username" not in have:
        return []
    sel = ", ".join(c if c in have else "NULL" for c in CONTACT_COLS)
    out = []
    for row in conn.execute("SELECT %s FROM contact %s" % (sel, where), params):
        r = dict(zip(CONTACT_COLS, row))
        for c in CONTACT_COLS:  # 文字列不是文字（NULL、BLOB）当空串，整数列不是整数当 0；extra_buffer 是 BLOB，留成 bytes，不是 BLOB 当空
            if c in ("local_type", "verify_flag"):
                r[c] = r[c] if isinstance(r[c], int) else 0
            elif c == "extra_buffer":
                r[c] = bytes(r[c]) if isinstance(r[c], (bytes, bytearray, memoryview)) else b""
            else:
                r[c] = r[c] if isinstance(r[c], str) else ""
        out.append(r)
    return out


def _entry(r: dict) -> dict | None:
    """一个 contact 行 → 列表里的一项；不该列的（见 kind_of）、没有 username 的是 None。"""
    kind = kind_of(r["username"], r["local_type"], r["verify_flag"]) if r["username"] else None
    if kind is None:
        return None
    remark, nick = r["remark"], r["nick_name"]
    pinyin, abbr = (r["remark_quan_pin"], r["remark_pin_yin_initial"]) if remark else (r["quan_pin"], r["pin_yin_initial"])
    name, pinyin, abbr = remark or nick or r["username"], pinyin.strip().lower(), abbr.strip().lower()
    return {"id": r["username"], "name": name, "remark": remark, "nick": nick, "alias": r["alias"], "kind": kind,
            "initial": initial_of(pinyin, name), "pinyin": pinyin, "abbr": abbr}


def load(db_path: str) -> list:
    """整个联系人目录：每项 {id, name, remark, nick, alias, kind, initial, pinyin, abbr}。name 是备注，没有用昵称，再没有用 id。
    排序：按 KINDS 的段、分组字母（# 最后）、全拼、名字。库打不开抛 sqlite3.Error。"""
    with _open(db_path) as conn:
        rows = _contacts(conn)
    items = [e for e in map(_entry, rows) if e]
    items.sort(key=lambda c: (KINDS.index(c["kind"]), c["initial"] == "#", c["initial"], c["pinyin"], c["name"].casefold()))
    return items


def detail(db_path: str, username: str) -> dict | None:
    """名片：{id, name, remark, nick, alias, kind, signature}（好友的签名见 signature_of，别的 kind 是 description；都没有是空串）；群另加 count（总人数）和 members（最多 MEMBER_LIMIT 个 {id, name}）。
    不在目录里的（陌生人、系统号、没有这个人）是 None。库打不开抛 sqlite3.Error。"""
    with _open(db_path) as conn:
        rows = _contacts(conn, "WHERE username = ?", (username,))
        entry = _entry(rows[0]) if rows else None
        if entry is None:
            return None
        out = {k: entry[k] for k in ("id", "name", "remark", "nick", "alias", "kind")}
        # 好友：extra_buffer 的第 4 号字段，没有可用的才退到 description。公众号、群、企业微信只取 description（公众号的简介就是它）：
        # 第 4 号字段在这些行上是什么没核实过，不能顶掉它
        sig = signature_of(rows[0]["extra_buffer"]) if entry["kind"] == "friend" else ""
        out["signature"] = sig or rows[0]["description"]
        if entry["kind"] == "group":
            out.update(_members(conn, username))
    return out


def nick_of(db_path: str, username: str) -> str:
    """这个微信号在联系人库里的昵称，没有昵称用备注，再没有（或没有这个号）是空串。直接按微信号查，不经过 load / kind_of：
    自己那一行的 local_type 不一定是好友（真库里 wxid_ 开头的有 0、2 的）。库打不开抛 sqlite3.Error。"""
    with _open(db_path) as conn:
        rows = _contacts(conn, "WHERE username = ?", (username,))
    return (rows[0]["nick_name"] or rows[0]["remark"]) if rows else ""


def _members(conn, room: str) -> dict:
    """群成员 {count, members}：查法同上游 get_group_members（contact.id → chatroom_member.room_id → member_id → contact）。
    名字备注优先，没有用昵称，再没有用 id；群主排最前，别的按名字排。缺表或缺列是 0 个。"""
    if "id" not in _columns(conn, "contact") or not {"room_id", "member_id"} <= _columns(conn, "chatroom_member"):
        return {"count": 0, "members": []}
    room_id = conn.execute("SELECT id FROM contact WHERE username = ?", (room,)).fetchone()
    if room_id is None:
        return {"count": 0, "members": []}
    owner = ""
    if {"id", "owner"} <= _columns(conn, "chat_room"):
        row = conn.execute("SELECT owner FROM chat_room WHERE id = ?", (room_id[0],)).fetchone()
        owner = row[0] if row and isinstance(row[0], str) else ""
    ids = [r[0] for r in conn.execute("SELECT DISTINCT member_id FROM chatroom_member WHERE room_id = ?", (room_id[0],))]
    members = []
    if ids:
        for r in _contacts(conn, "WHERE id IN (%s)" % ",".join("?" * len(ids)), ids):
            members.append({"id": r["username"], "name": r["remark"] or r["nick_name"] or r["username"]})
    members.sort(key=lambda m: (m["id"] != owner, m["name"].casefold()))
    return {"count": len(ids), "members": members[:MEMBER_LIMIT]}


def avatar(db_path: str, username: str) -> tuple[bytes, str] | None:
    """head_image.db（表 head_image，列 username、image_buffer）里这个人的头像：(图片字节, MIME)。
    没有这个人、表或列不对、内容不是 JPEG / PNG 这类图片是 None。库打不开抛 sqlite3.Error。"""
    with _open(db_path) as conn:
        if not {"username", "image_buffer"} <= _columns(conn, "head_image"):
            return None
        row = conn.execute("SELECT image_buffer FROM head_image WHERE username = ? LIMIT 1", (username,)).fetchone()
    if row is None or not isinstance(row[0], (bytes, bytearray, memoryview)):
        return None
    data = bytes(row[0])
    mime = wechat_media.sniff(data)
    return (data, mime) if mime else None
