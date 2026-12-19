"""联系人目录单测（wechat_contacts）：分类、签名、首字母、列表排序、名片、群成员、头像、自己的昵称。用 tests/wechat_fixtures.py 造的假库，不碰真实微信。

用法：.venv/bin/python -u tests/test_contacts.py
"""
import random, sqlite3, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, raises, tmpdir, summary
import wechat_fixtures as fx

from wechat_contacts import KINDS, SYSTEM, kind_of, initial_of, load, detail, avatar, signature_of, nick_of

D = tmpdir()
C, H = str(D / "contact.db"), str(D / "head_image.db")
fx.make_contact_db(C)
fx.make_head_db(H)

check("KINDS 的顺序就是列表的分段顺序", KINDS == ("group", "official", "openim", "friend"), KINDS)
# 分类按真库（spec 6.1）：群 @chatroom 且 local_type 2；公众号 gh_ 且 local_type 1；企业微信 @openim 且 local_type 5；
# 好友 local_type 1 且 verify_flag 0，再排除系统号；前后缀对的号 local_type 不对就是 None，不能掉进好友
CASES = [(("wxid_a", 1, 0), "friend"), (("custom_id", 1, 0), "friend"),
         (("123@chatroom", 2, 0), "group"), (("123@chatroom", 3, 0), None), (("123@chatroom", 0, 0), None), (("123@chatroom", 1, 0), None),
         (("gh_x", 1, 24), "official"), (("gh_x", 1, 0), "official"), (("gh_x", 0, 24), None), (("gh_x", 4, 24), None), (("gh_x", 2, 0), None),
         (("x@openim", 5, 0), "openim"), (("x@openim", 6, 0), None), (("x@openim", 0, 0), None), (("x@openim", 1, 0), None),
         (("wxid_s", 3, 0), None), (("wxid_a", 0, 0), None), (("wxid_a", 2, 0), None), (("wxid_a", 5, 0), None),
         (("wxid_v", 1, 24), None), (("wxid_v", 1, 28), None), (("wxid_v", 1, 56), None), (("wxid_v", 1, 1), None)]
got_kinds = [(r, kind_of(*r)) for r, _ in CASES]
check("分类：群、公众号、企业微信、好友各按 local_type（和 verify_flag）收紧，不对的是 None", got_kinds == CASES, [g for g, c in zip(got_kinds, CASES) if g != c])
PROBED_SYSTEM = {"filehelper", "weixin", "fmessage", "medianote", "floatbottle", "qmessage", "qqmail", "notifymessage"}
OTHER_SYSTEM = {"tmessage", "newsapp", "qqsafe", "mphelper"}  # 这个库里没有，别人的库里可能有（发行版跑在别人的库上），留着
check("系统号清单含真库里有的那 8 个和另外 4 个候选，不管 local_type 是 0 还是 1 都不收",
      (PROBED_SYSTEM | OTHER_SYSTEM) <= SYSTEM and all(kind_of(u, lt, 0) is None for u in PROBED_SYSTEM | OTHER_SYSTEM for lt in (0, 1)), sorted(SYSTEM))
check("首字母", (initial_of("ajie", "阿杰"), initial_of("", "Bob"), initial_of("", "张三"), initial_of("", "123")) == ("A", "B", "#", "#"),
      (initial_of("ajie", "阿杰"), initial_of("", "Bob"), initial_of("", "张三"), initial_of("", "123")))
check("首字母：拼音不是字母时看名字，名字空是 #", (initial_of("1abc", "Zed"), initial_of("", ""), initial_of("Ajie", "x")) == ("Z", "#", "A"),
      (initial_of("1abc", "Zed"), initial_of("", ""), initial_of("Ajie", "x")))

rows = load(C)
check("列表：分段顺序、# 在最后、备注优先",
      [(c["id"], c["kind"], c["initial"]) for c in rows] == [("123@chatroom", "group", "#"), ("gh_x", "official", "#"), ("x@openim", "openim", "#"),
                                                              ("wxid_a", "friend", "A"), ("wxid_b", "friend", "B"), ("wxid_sig", "friend", "S"),
                                                              ("wxid_badsig", "friend", "T"), ("wxid_trunc", "friend", "U"), ("wxid_c", "friend", "#")],
      [(c["id"], c["kind"], c["initial"]) for c in rows])
check("列表：就是 fixtures 里写的 LISTED_IDS（别的测试数人数用它）", [c["id"] for c in rows] == fx.LISTED_IDS, [c["id"] for c in rows])
by = {c["id"]: c for c in rows}
check("列表：名字取备注，没有备注取昵称；备注、昵称、微信号、全拼、拼音首字母都在，拼音随名字走（备注的）并小写",
      by["wxid_a"] == {"id": "wxid_a", "name": "阿杰", "remark": "阿杰", "nick": "Jay", "alias": "jay_run", "kind": "friend", "initial": "A",
                       "pinyin": "ajie", "abbr": "aj"}
      and by["wxid_b"]["name"] == "Bob" and by["wxid_b"]["remark"] == "" and by["wxid_b"]["pinyin"] == "" and by["wxid_b"]["abbr"] == "", by["wxid_a"])
check("列表：陌生人、系统号不收，群里的陌生成员也不收", not {"wxid_s", "filehelper", "wxid_m00"} & set(by), sorted(by))
check("列表：local_type 不对的群（3、0）、公众号（4）、企业微信（6）不收；verify_flag 非 0 的号不当好友；自己（local_type 0）不在列表里",
      not {"456@chatroom", "789@chatroom", "gh_old", "y@openim", "wxid_v", "wxid_me"} & set(by), sorted(by))
check("列表不受签名影响：每项还是那 9 个字段，没有签名、extra_buffer 漏进来；有 extra_buffer 的人（含截断的）照样在列表里",
      all(set(c) == {"id", "name", "remark", "nick", "alias", "kind", "initial", "pinyin", "abbr"} for c in rows)
      and {"wxid_sig", "wxid_badsig", "wxid_trunc"} <= set(by), [sorted(c) for c in rows][:1])

d = detail(C, "wxid_a")
check("人名片：extra_buffer 里没有第 4 号字段，签名退到 description", d["signature"] == "跑长线", d)
check("人名片：字段、没有群才有的 count 和 members",
      d == {"id": "wxid_a", "name": "阿杰", "remark": "阿杰", "nick": "Jay", "alias": "jay_run", "kind": "friend", "signature": "跑长线"}, d)
g = detail(C, "123@chatroom")
check("群名片：总数和前 40 个", (g["count"], len(g["members"])) == (45, 40), (g["count"], len(g["members"])))
check("群名片：成员只有 id 和名字（备注优先），群主排最前，别的按名字排，没有重复",
      g["members"][0] == {"id": "wxid_a", "name": "阿杰"} and all(set(m) == {"id", "name"} for m in g["members"])
      and len({m["id"] for m in g["members"]}) == 40 and g["kind"] == "group" and g["name"] == "跑步群", g["members"][:3])
sigs = {u: detail(C, u)["signature"] for u in ("wxid_sig", "wxid_badsig", "wxid_trunc", "wxid_b")}
check("人名片：签名取 extra_buffer 的第 4 号字段，去掉首尾空白，优先于 description", sigs["wxid_sig"] == fx.SIGNATURE, sigs)
check("人名片：第 4 号字段是坏 UTF-8，退到 description", sigs["wxid_badsig"] == "旧描述", sigs)
others = {u: detail(C, u)["signature"] for u in ("gh_x", "123@chatroom", "x@openim")}
check("名片：公众号、群、企业微信只取 description，extra_buffer 里的第 4 号字段（这些行上没核实过）不顶掉它",
      others == {"gh_x": "做智驾的公众号", "123@chatroom": "", "x@openim": ""}, others)
check("人名片：extra_buffer 截断，不抛，退到 description", sigs["wxid_trunc"] == "截断时的描述", sigs)
check("人名片：extra_buffer 和 description 都没有，签名是空串（页面不写这一行）", sigs["wxid_b"] == "", sigs)
o = detail(C, "gh_x")
check("公众号名片：简介在 signature，没有 count", o["kind"] == "official" and o["signature"] == "做智驾的公众号" and "count" not in o, o)
NOT_LISTED = ("wxid_s", "filehelper", "nobody", "456@chatroom", "gh_old", "y@openim", "wxid_v", "wxid_me")
check("名片：陌生人、系统号、不存在的、local_type 或 verify_flag 不对的都是 None", [detail(C, u) for u in NOT_LISTED] == [None] * len(NOT_LISTED),
      [u for u in NOT_LISTED if detail(C, u)])

check("头像", (avatar(H, "wxid_a")[1], avatar(H, "wxid_b")[1], avatar(H, "nobody"), avatar(H, "wxid_bad")) == ("image/jpeg", "image/png", None, None),
      (avatar(H, "wxid_a"), avatar(H, "wxid_b"), avatar(H, "nobody"), avatar(H, "wxid_bad")))
check("头像：给的是库里那段字节", avatar(H, "wxid_a") == (fx.JPEG, "image/jpeg") and avatar(H, "wxid_b") == (fx.PNG, "image/png"), None)

# 签名解析器：只解最外层 protobuf、只认长度前缀的第 4 号字段，坏的、截断的、类型不对的都当没有；从不抛
V, L = fx.pb_varint, fx.pb_len
good = V(1, 2) + L(4, " 跑步，写代码\n ".encode()) + L(5, b"CN")
check("签名解析：第 4 号字段，去掉首尾空白", signature_of(good) == "跑步，写代码", signature_of(good))
ML = {"a\nb": "a\nb", "a\r\nb": "a\r\nb", "a\tb": "a\tb", "第一行\n第二行\n\n第四行 ": "第一行\n第二行\n\n第四行"}
check("签名解析：多行的签名照收（中间的 \\n、\\r\\n、\\t 保留，首尾空白去掉）", all(signature_of(L(4, k.encode())) == v for k, v in ML.items()),
      {k: signature_of(L(4, k.encode())) for k in ML})
check("签名解析：第 4 号字段在别的字段前后都行；表情、组合字符、全角空格在中间都保留",
      signature_of(L(5, b"CN") + L(4, "😀 a\u200db\u3000c".encode())) == "😀 a\u200db\u3000c", signature_of(L(5, b"CN") + L(4, "😀 a\u200db\u3000c".encode())))
BAD_SIG = {"没有这个字段": V(1, 2) + L(5, b"CN"), "空的字节串": b"", "字段是空串": L(4, b""), "只有空白": L(4, " \t\n\u3000".encode()),
           "坏 UTF-8": L(4, b"\xff\xfe"), "半个汉字": L(4, "跑".encode()[:2]), "NUL": L(4, b"ab\x00cd"),
           "控制字符 \\x1b": L(4, b"a\x1bb"), "DEL": L(4, b"a\x7fb"), "C1 控制字符": L(4, "a\u0085b".encode()),
           "嵌套 protobuf 的字节 \\x08": L(4, b"a\x08b"), "嵌套 protobuf 的字节 \\x10": L(4, b"a\x10b"), "嵌套 protobuf 的字节 \\x12": L(4, b"a\x12b"),
           "嵌套 protobuf 的整段": L(4, b"\x08\x01\x12\x03abc"),
           "第 4 号是整数不是字符串": V(4, 5), "第 4 号是 32 位定长": b"\x25" + b"\x01\x00\x00\x00", "第 4 号是 64 位定长": b"\x21" + b"\x01" + b"\x00" * 7,
           "只在嵌套消息里（不是最外层）": L(1, L(4, b"abc")), "长度前缀越界": b"\x22\x09abc", "长度前缀是超长的整数": b"\x22" + b"\xff" * 12 + b"\x01abc",
           "标签的整数没写完": b"\xa2", "前面有没法跳过的类型（group）": b"\x0b" + L(4, b"abc"),
           "前面的字段截断": b"\x0a\x7fab" + L(4, b"abc"), "前面的定长字段截断": b"\x09\x01\x02" + L(4, b"abc")}
got_bad = {k: signature_of(v) for k, v in BAD_SIG.items()}
check("签名解析：没有、坏 UTF-8、控制字符（\\n \\r \\t 以外的 C0、DEL、C1）、类型不对、不在最外层、越界、截断，都是空串，不抛", all(v == "" for v in got_bad.values()), {k: v for k, v in got_bad.items() if v})
check("签名解析：不是字节（None、str、数字）也是空串", [signature_of(x) for x in (None, "abc", 5)] == ["", "", ""], None)
check("签名解析：bytearray、memoryview 也行", signature_of(bytearray(good)) == signature_of(memoryview(good)) == "跑步，写代码", None)
# 把一段好数据在每一个位置截断、再用随机字节喂：从不抛
rng, boom = random.Random(20261218), []
samples = [good[:i] for i in range(len(good) + 1)] + [fx.EXTRA[u][:i] for u in fx.EXTRA for i in range(len(fx.EXTRA[u]) + 1)]
samples += [bytes(rng.randrange(256) for _ in range(rng.randrange(0, 40))) for _ in range(3000)]
samples += [good[:3] + bytes(rng.randrange(256) for _ in range(rng.randrange(0, 12))) + good[3:] for _ in range(500)]
for b in samples:
    try:
        r = signature_of(b)
        assert isinstance(r, str) and r == r.strip()
    except Exception as e:
        boom.append((b, repr(e)))
check("签名解析：好数据的每个截断位置、%d 条随机字节，都不抛、都是干净的字符串" % len(samples), not boom, boom[:2])

# 自己的昵称：按微信号直接查，不管 local_type（自己那一行不一定是好友）；昵称，没有用备注，再没有空串
check("昵称：自己那行 local_type 是 0（列表里没有它），照样取到昵称", nick_of(C, "wxid_me") == "Ray" and "wxid_me" not in by, nick_of(C, "wxid_me"))
check("昵称：取昵称不是备注（有备注的好友也是昵称）；陌生人、系统号也能查", (nick_of(C, "wxid_a"), nick_of(C, "wxid_s"), nick_of(C, "filehelper")) == ("Jay", "路人", "文件传输助手"),
      (nick_of(C, "wxid_a"), nick_of(C, "wxid_s"), nick_of(C, "filehelper")))
check("昵称：没有昵称用备注（local_type 0 的群只有备注）", nick_of(C, "789@chatroom") == "已退出的群", nick_of(C, "789@chatroom"))
check("昵称：库里没有这个号是空串", nick_of(C, "nobody") == "", nick_of(C, "nobody"))

# —— 以下是补充的边界 ——
# 暂定的库结构里缺的列按空串算：没有拼音列、没有群表
D2 = tmpdir()
C2 = str(D2 / "contact.db")
fx.make_contact_db(C2, with_pinyin=False)
conn = sqlite3.connect(C2)
conn.executescript("DROP TABLE chat_room; DROP TABLE chatroom_member;")
conn.commit(); conn.close()
rows2 = {c["id"]: c for c in load(C2)}
check("缺拼音列：pinyin、abbr 是空串，首字母看名字；名字照样取备注", rows2["wxid_a"]["pinyin"] == "" and rows2["wxid_a"]["abbr"] == "" and rows2["wxid_a"]["name"] == "阿杰"
      and rows2["wxid_a"]["initial"] == "#" and rows2["wxid_b"]["initial"] == "B", rows2["wxid_a"])
g2 = detail(C2, "123@chatroom")
check("缺群表：群名片 count 是 0、members 是空", g2["count"] == 0 and g2["members"] == [], g2)

# 同一个字母里按全拼排；没有全拼再按名字排（这个最小库连拼音列都没有）
D3 = tmpdir()
C3 = str(D3 / "contact.db")
conn = sqlite3.connect(C3)
conn.execute("CREATE TABLE contact (username TEXT, local_type INTEGER, nick_name TEXT, remark TEXT)")
conn.executemany("INSERT INTO contact VALUES (?, 1, ?, '')", [("wxid_1", "Zed"), ("wxid_2", "Ann"), ("wxid_3", "Amy"), ("wxid_4", "")])
conn.commit(); conn.close()
got3 = [(c["id"], c["name"], c["initial"]) for c in load(C3)]
check("缺列的最小库（没有拼音、alias、description 列）：同字母按名字排（Amy 在 Ann 前），没有名字用微信号、首字母取它的第一个字母",
      got3 == [("wxid_3", "Amy", "A"), ("wxid_2", "Ann", "A"), ("wxid_4", "wxid_4", "W"), ("wxid_1", "Zed", "Z")], got3)
check("缺列的最小库：名片的 alias、signature 是空串", (detail(C3, "wxid_1")["alias"], detail(C3, "wxid_1")["signature"]) == ("", ""), detail(C3, "wxid_1"))

# 路径里有空格、# 和 ?：只读打开用的 URI 要转义，不然打不开
D4 = tmpdir() / "a b#c?d"
D4.mkdir()
fx.make_contact_db(D4 / "contact.db")
fx.make_head_db(D4 / "head_image.db")
check("路径里有空格、# 和 ?，照样读得出", len(load(str(D4 / "contact.db"))) == len(fx.LISTED_IDS) and avatar(str(D4 / "head_image.db"), "wxid_a")[1] == "image/jpeg", None)

# 只读：读完库文件一个字节没变，也不会因为库不存在就凭空建一个
before = Path(C).read_bytes()
load(C); detail(C, "123@chatroom"); avatar(H, "wxid_a")
missing = str(D / "no" / "contact.db")
check("只读：读完库文件不变", Path(C).read_bytes() == before, None)
check("库文件不在是 sqlite3.Error（不凭空建库）", raises(lambda: load(missing), sqlite3.Error) and not Path(missing).exists(), None)

# 没有 head_image 表、列不对：头像是 None，不抛
D5 = tmpdir()
H5 = str(D5 / "head_image.db")
conn = sqlite3.connect(H5)
conn.execute("CREATE TABLE other (x INTEGER)")
conn.commit(); conn.close()
H6 = str(D5 / "h6.db")
conn = sqlite3.connect(H6)
conn.execute("CREATE TABLE head_image (user TEXT, img BLOB)")
conn.commit(); conn.close()
check("头像库缺表或缺列：None", avatar(H5, "wxid_a") is None and avatar(H6, "wxid_a") is None, None)
# 没有 contact 表：列表是空、名片是 None
check("没有 contact 表：列表空、名片 None、昵称空串", load(H5) == [] and detail(H5, "wxid_a") is None and nick_of(H5, "wxid_a") == "", None)
check("缺列的最小库：昵称照样取（没有 extra_buffer、remark 也行）", (nick_of(C3, "wxid_1"), nick_of(C3, "wxid_4")) == ("Zed", ""), (nick_of(C3, "wxid_1"), nick_of(C3, "wxid_4")))
check("昵称：库打不开是 sqlite3.Error（不凭空建库）", raises(lambda: nick_of(missing, "wxid_me"), sqlite3.Error) and not Path(missing).exists(), None)

summary()
