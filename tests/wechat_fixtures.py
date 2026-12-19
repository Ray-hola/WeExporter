"""造假的微信 contact.db、head_image.db：test_contacts.py、test_console.py、test_fastdb.py 共用。只用标准库。

表结构取自真库探测（spec 第 12 节，2026-12-18）：contact 表的列（local_type、verify_flag、四个拼音列、extra_buffer）、
群成员表 chat_room / chatroom_member、头像表 head_image(username, image_buffer)。分类规则在 wechat_contacts.py 顶部，
这里的假数据照真库的各种形状造（local_type 不同的群、公众号、企业微信，verify_flag 非 0 的号，签名在 extra_buffer 里等）。
"""
import sqlite3

JPEG = b"\xff\xd8\xff\xe0" + b"fake-jpeg"
PNG = b"\x89PNG\r\n\x1a\n" + b"fake-png"


def _varint(n):
    out = bytearray()
    while True:
        b, n = n & 0x7F, n >> 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def pb_len(num, data):
    """protobuf 的一个长度前缀字段（wire type 2）。"""
    return _varint(num << 3 | 2) + _varint(len(data)) + data


def pb_varint(num, value):
    """protobuf 的一个整数字段（wire type 0）。"""
    return _varint(num << 3) + _varint(value)


SIGNATURE = "爱跑步，也爱代码"
# extra_buffer 的样子照真库：最外层 protobuf，第 4 号字段是签名，紧挨着的 5、6、7 号是国家、省、市的拼音；没有的人是几个字节的空壳
EMPTY_EXTRA = b"\x0a\x00"
EXTRA = {
    "wxid_sig": pb_varint(1, 2) + pb_len(4, (" " + SIGNATURE + " \n").encode()) + pb_len(5, b"CN") + pb_len(6, b"Zhejiang") + pb_len(7, b"Hangzhou"),
    "wxid_badsig": pb_varint(1, 2) + pb_len(4, b"\xff\xfe\xfd") + pb_len(5, b"CN"),  # 第 4 号字段不是合法 UTF-8
    "wxid_trunc": pb_varint(1, 2) + pb_len(4, "半截签名".encode())[:-3],  # 长度前缀说 12 字节，实际只剩 9 个：截断
    # 公众号、群、企业微信：第 4 号字段在这些行上没核实过是什么，名片只取 description，不能被它顶掉
    "gh_x": pb_varint(1, 2) + pb_len(4, "公众号 extra_buffer 里的第 4 号字段".encode()),
    "123@chatroom": pb_len(4, "群 extra_buffer 里的第 4 号字段".encode()),
    "x@openim": pb_len(4, "企业微信 extra_buffer 里的第 4 号字段".encode()),
}

# (username, local_type, nick_name, remark, alias, description, verify_flag, quan_pin, pin_yin_initial, remark_quan_pin, remark_pin_yin_initial)
PEOPLE = [
    ("wxid_a", 1, "Jay", "阿杰", "jay_run", "跑长线", 0, "jay", "J", "ajie", "AJ"),  # 有备注：名字、拼音都按备注；extra_buffer 里没有签名，签名退到 description
    ("wxid_b", 1, "Bob", "", "", "", 0, "", "", "", ""),  # 只有昵称、没有拼音；签名哪里都没有
    ("wxid_c", 1, "张三", "", "", "", 0, "", "", "", ""),  # 中文昵称、没有拼音
    ("wxid_sig", 1, "Sam", "", "", "旧的描述", 0, "", "", "", ""),  # 签名在 extra_buffer 的第 4 号字段（description 也有值，不该取它）
    ("wxid_badsig", 1, "Tom", "", "", "旧描述", 0, "", "", "", ""),  # 第 4 号字段是坏 UTF-8：退到 description
    ("wxid_trunc", 1, "Una", "", "", "截断时的描述", 0, "", "", "", ""),  # extra_buffer 截断：不抛，退到 description
    # 自己：local_type 不是 1（真库里 wxid_ 开头的有 local_type 0、2 的），所以不是好友、不在列表里，/api/me 照样要有名字
    ("wxid_me", 0, "Ray", "", "", "", 0, "ray", "R", "", ""),
    ("wxid_v", 1, "老公众号", "", "", "", 24, "", "", "", ""),  # local_type 1 但 verify_flag 非 0，多半是没有 gh_ 前缀的老公众号：不是好友
    ("123@chatroom", 2, "跑步群", "", "", "", 0, "", "", "", ""),
    ("456@chatroom", 3, "旧群", "", "", "", 0, "", "", "", ""),  # local_type 3 的群：不列
    ("789@chatroom", 0, "", "已退出的群", "", "", 0, "", "", "", ""),  # local_type 0、没有昵称只有备注（真库 5 个）：不列
    ("gh_x", 1, "某公众号", "", "", "做智驾的公众号", 24, "", "", "", ""),
    ("gh_old", 4, "取消关注的号", "", "", "", 24, "", "", "", ""),  # local_type 不是 1 的 gh_：不列
    ("x@openim", 5, "企业同事", "", "", "", 0, "", "", "", ""),
    ("y@openim", 6, "只在企业微信群里见过", "", "", "", 0, "", "", "", ""),  # local_type 不是 5 的 @openim：不列
    ("wxid_s", 3, "路人", "", "", "", 0, "", "", "", ""),  # 陌生人（只在群里见过）
    ("filehelper", 1, "文件传输助手", "", "", "", 0, "", "", "", ""),  # 系统号
]
# 列表里该有的人，按段和排序的顺序：群、公众号、企业微信，然后好友按首字母（# 在最后）
LISTED_IDS = ["123@chatroom", "gh_x", "x@openim", "wxid_a", "wxid_b", "wxid_sig", "wxid_badsig", "wxid_trunc", "wxid_c"]
GROUP = "123@chatroom"
GROUP_OWNER = "wxid_a"
STRANGERS_IN_GROUP = 41  # wxid_a、wxid_b、wxid_c 加自己 + 41 个陌生人 = 45 人


def make_contact_db(path, with_pinyin=True):
    """建 contact.db，放 PEOPLE 里这些人、群 GROUP（45 个成员，群主 GROUP_OWNER）。"""
    pinyin = ", quan_pin TEXT, pin_yin_initial TEXT, remark_quan_pin TEXT, remark_pin_yin_initial TEXT" if with_pinyin else ""
    conn = sqlite3.connect(str(path))
    conn.executescript(
        "CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT UNIQUE, local_type INTEGER, alias TEXT, remark TEXT,"
        " nick_name TEXT, description TEXT, verify_flag INTEGER, small_head_url TEXT, big_head_url TEXT, extra_buffer BLOB%s);"
        "CREATE TABLE chat_room (id INTEGER PRIMARY KEY, username TEXT, owner TEXT);"
        "CREATE TABLE chatroom_member (room_id INTEGER, member_id INTEGER);" % pinyin)
    ids = {}
    for u, lt, nick, remark, alias, desc, vf, qp, pyi, rqp, rpyi in PEOPLE:
        cols = "username, local_type, nick_name, remark, alias, description, verify_flag, small_head_url, big_head_url, extra_buffer"
        vals = [u, lt, nick, remark, alias, desc, vf, "http://x/s", "http://x/b", EXTRA.get(u, EMPTY_EXTRA)]
        if with_pinyin:
            cols += ", quan_pin, pin_yin_initial, remark_quan_pin, remark_pin_yin_initial"
            vals += [qp, pyi, rqp, rpyi]
        ids[u] = conn.execute("INSERT INTO contact (%s) VALUES (%s)" % (cols, ",".join("?" * len(vals))), vals).lastrowid
    members = [ids["wxid_a"], ids["wxid_b"], ids["wxid_c"], ids["wxid_me"]]
    for i in range(STRANGERS_IN_GROUP):
        members.append(conn.execute("INSERT INTO contact (username, local_type, nick_name) VALUES (?, 3, ?)",
                                    ("wxid_m%02d" % i, "成员%02d" % i)).lastrowid)
    conn.execute("INSERT INTO chat_room (id, username, owner) VALUES (?, ?, ?)", (ids[GROUP], GROUP, GROUP_OWNER))
    conn.executemany("INSERT INTO chatroom_member (room_id, member_id) VALUES (?, ?)", [(ids[GROUP], m) for m in members])
    conn.commit()
    conn.close()


def make_head_db(path):
    """建 head_image.db：wxid_a 是 JPEG，wxid_b 是 PNG，wxid_bad 的内容认不出是图片。"""
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE head_image (username TEXT PRIMARY KEY, image_buffer BLOB, update_time INTEGER)")
    conn.executemany("INSERT INTO head_image VALUES (?, ?, 1)",
                     [("wxid_a", JPEG), ("wxid_b", PNG), ("wxid_bad", b"xxxx")])
    conn.commit()
    conn.close()
