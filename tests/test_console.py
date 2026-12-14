"""wechat 监控转发控制台单测：pipeline / destinations / monitor / HTTP handler。不碰真实微信。

用法：python3 tests/test_console.py（用同目录的 stub-wechat-cli 假装微信数据）
"""
import hashlib, hmac, json, os, socket, sys, tempfile, threading, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJ, STUB = str(HERE.parent), str(HERE / "stub-wechat-cli")
STATE = str(Path(tempfile.mkdtemp()) / "stub-state.json")
sys.path.insert(0, PROJ)
os.environ["WECHAT_CLI_BIN"] = STUB
os.environ["STUB_STATE"] = STATE

import wechat_pipeline as pipeline
import wechat_destinations as dest
import wechat_monitor as monitor
import wechat_cli_web as web
import wechat_records as wr
wr.ARCHIVE_DIR, wr.EXPORT_DIR = Path(tempfile.mkdtemp()) / "微信消息", Path(tempfile.mkdtemp())  # 不碰真的「下载」

fails = 0
def check(label, ok, got=None):
    global fails
    print(("PASS " if ok else "FAIL ") + label + ("" if ok else "  got=" + repr(got)))
    if not ok:
        fails += 1

def _raises(fn, exc, text=""):
    try:
        fn()
        return False
    except exc as e:
        return text in str(e)
    except Exception:
        return False

def set_state(obj):
    Path(STATE).write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    argv = Path(STATE + ".argv")
    if argv.exists():
        argv.unlink()

def tmpdir():
    d = tempfile.mkdtemp(dir="/tmp" if False else None)
    return Path(d)

# ---------- pipeline ----------
p = pipeline.parse_line("[2026-12-01 09:03] 张三: 看看 https://x.com")
check("parse_line 普通", p["sender"] == "张三" and p["time"] == "2026-12-01 09:03" and p["text"].startswith("看看"), p)
p = pipeline.parse_line("[2026-12-01 09:03:12] [系统] 某人加入群聊")
check("parse_line 系统 + 秒", p["sender"] == "[系统]" and p["text"] == "某人加入群聊", p)
links = pipeline.article_links("看 https://mp.weixin.qq.com/s?__biz=AAA&mid=1&idx=2&sn=x&scene=9#rd 和 https://other.com/a")
check("article_links 规范化+过滤", links == ["https://mp.weixin.qq.com/s?__biz=AAA&mid=1&idx=2&sn=x"], links)
check("article_links 截断链接丢弃", pipeline.article_links("https://mp.weixin.qq.com/s/abc...") == [], None)
p = pipeline.parse_search_line("[2026-12-01 09:03] [群A] 张三: 找到了")
check("parse_search_line 拆出会话", p["chat"] == "群A" and p["sender"] == "张三" and p["text"] == "找到了", p)
check("query_args 校验日期", _raises(lambda: pipeline.query_args(start="2026/12/01"), ValueError)
      and pipeline.query_args("2026-12-01", "2026-12-02", "link") == ["--start-time", "2026-12-01", "--end-time", "2026-12-02", "--type", "link"], None)
check("query_args 拒绝未知类型", _raises(lambda: pipeline.query_args(msg_type="evil"), ValueError), None)
from datetime import datetime as _dt
_at = int(_dt(2026, 12, 1, 9, 10, 0).timestamp())
check("query_args at：--end-time 取到这一秒（本机时间），盖过 end，位置不变",
      pipeline.query_args("2026-12-01", "2026-12-05", "link", at=_at) == ["--start-time", "2026-12-01", "--end-time", "2026-12-01 09:10:00", "--type", "link"]
      and pipeline.query_args(at=_at) == ["--end-time", "2026-12-01 09:10:00"] and pipeline.query_args(at=None) == [], pipeline.query_args(at=_at))
check("query_args 拒绝不合理的 at（不是整数、布尔值、负数、超出范围）",
      all(_raises(lambda v=v: pipeline.query_args(at=v), ValueError) for v in ("2026-12-01", 1.5, True, -1, 10 ** 12)), None)

set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "unread": 2,
                         "last_message": "hi", "time": "12-01 09:03", "timestamp": 1000}]})
rows = pipeline.list_sessions(STUB)
check("list_sessions", len(rows) == 1 and rows[0]["username"] == "a@chatroom", rows)
check("setup_status ready（有 keys 时）", pipeline.setup_status(STUB)["state"] in ("ready", "no_keys", "wechat_not_running"), None)
cmd = pipeline.init_command("/x/wechat-cli")
check("init_command 含 init 和 chown", "init --force" in cmd and "chown -R" in cmd, cmd)

# ---------- 卡片还原（wechat_cli_plus） ----------
import wechat_cli_plus as plus
ART = ("<msg><appmsg appid='' sdkver='0'><title>端到端智驾的数据闭环</title><des>一篇讲数据闭环的长文</des><type>5</type>"
       "<url>http://mp.weixin.qq.com/s?__biz=MzA5&amp;mid=2650&amp;idx=1&amp;sn=abc&amp;chksm=x&amp;scene=21#rd</url>"
       "<sourcedisplayname>算力观察</sourcedisplayname></appmsg></msg>")
t = plus.format_card(ART)
check("文章卡片：标题+来源+原始链接+摘要", t.split("\n")[0] == "[链接] 端到端智驾的数据闭环（算力观察）"
      and "mp.weixin.qq.com/s?__biz=MzA5&mid=2650" in t and t.endswith("一篇讲数据闭环的长文"), t)
check("文章卡片的链接能被抽成公众号文章", pipeline.article_links(t) == ["https://mp.weixin.qq.com/s?__biz=MzA5&mid=2650&idx=1&sn=abc&chksm=x"],
      pipeline.article_links(t))
t = plus.format_card("<msg><appmsg><title>Q3 财报.pdf</title><type>6</type><appattach><totallen>1572864</totallen></appattach></appmsg></msg>")
check("文件卡片带大小", t == "[文件] Q3 财报.pdf（1.5 MB）", t)
REC = ("<recordinfo><datalist count='3'>"
       "<dataitem datatype='1'><sourcename>张三</sourcename><sourcetime>2026-12-01 09:00</sourcetime><datadesc>早上好</datadesc></dataitem>"
       "<dataitem datatype='5'><sourcename>李四</sourcename><sourcetime>2026-12-01 09:01</sourcetime><datatitle>一篇文章</datatitle>"
       "<link>https://mp.weixin.qq.com/s/RecLink1</link></dataitem>"
       "<dataitem datatype='2'><sourcename>王五</sourcename><sourcetime>2026-12-01 09:02</sourcetime></dataitem></datalist></recordinfo>")
t = plus.format_card("<msg><appmsg><title>群聊的聊天记录</title><type>19</type><recorditem><![CDATA[%s]]></recorditem></appmsg></msg>" % REC)
check("合并转发逐条展开", t.startswith("[聊天记录] 群聊的聊天记录（3 条）") and "张三 2026-12-01 09:00：早上好" in t
      and "https://mp.weixin.qq.com/s/RecLink1" in t and "王五 2026-12-01 09:02：[图片]" in t, t)
t = plus.format_card("<msg><appmsg><title>看这个</title><type>57</type><refermsg><type>49</type><displayname>赵六</displayname>"
                     "<content>%s</content></refermsg></appmsg></msg>" % ART.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))
check("引用卡片时显示被引卡片标题", t == "看这个\n  ↳ 回复 赵六: [链接] 端到端智驾的数据闭环（算力观察）", t)
t = plus.format_card("<msg><appmsg><title>微信转账</title><type>2000</type><wcpayinfo><paysubtype>1</paysubtype>"
                     "<feedesc>￥200.00</feedesc><pay_memo>午饭</pay_memo></wcpayinfo></appmsg></msg>")
check("转账带金额备注", t == "[转账] ￥200.00 午饭", t)
t = plus.format_card("<msg><appmsg><title>某个新卡片</title><type>9999</type><url>https://example.org/x</url></appmsg></msg>")
check("不认识的类型也保留标题和链接", t == "[卡片] 某个新卡片\nhttps://example.org/x", t)
t = plus.format_card("<msg><appmsg><title>截断的卡片</title><type>5</type><url>https://mp.weixin.qq.com/s/Trunc1</url>")
check("XML 不完整时用正则兜底", t == "[卡片] 截断的卡片\nhttps://mp.weixin.qq.com/s/Trunc1", t)
check("拒绝 DOCTYPE", plus.format_card("<!DOCTYPE x [<!ENTITY a 'b'>]><msg><appmsg><title>&a;</title></appmsg></msg>") is None, None)
check("不是卡片返回 None 交回上游", plus.format_card("普通文字") is None, None)
FEED = ("<msg><appmsg><title>当前微信版本不支持展示该内容</title><type>51</type><finderFeed><nickname>作者</nickname><desc>讲端到端</desc>"
        "<mediaCount>%s</mediaCount><mediaList><media><mediaType>%s</mediaType><videoPlayDuration>83</videoPlayDuration>"
        "<coverUrl>https://wxapp.tc.qq.com/251/20304/c?encfilekey=a&amp;token=b</coverUrl><thumbUrl>http://evil.example/t</thumbUrl>"
        "</media></mediaList></finderFeed></appmsg></msg>")
check("视频号：作者、描述、时长", plus.format_card(FEED % (1, 4)) == "[视频号] 作者：讲端到端（1:23）", plus.format_card(FEED % (1, 4)))
check("视频号图文：几张图", plus.format_card(FEED % (9, 2)) == "[视频号] 作者：讲端到端（9 张图）", plus.format_card(FEED % (9, 2)))
M = plus.format_media
check("语音：秒数", M(34, '<msg><voicemsg voicelength="3540" length="5940"/></msg>') == "[语音] 4 秒", M(34, '<msg><voicemsg voicelength="3540"/></msg>'))
check("视频：时长+大小", M(43, '<msg><videomsg playlength="75" length="2345678"/></msg>') == "[视频] 1:15（2.2 MB）", M(43, '<msg><videomsg playlength="75" length="2345678"/></msg>'))
check("图片：大小，0 不显示", M(3, '<msg><img length="204800" hdlength="0"/></msg>') == "[图片]（200.0 KB）", M(3, '<msg><img length="204800" hdlength="0"/></msg>'))
check("位置：地点+地址+坐标", M(48, '<msg><location x="31.23" y="121.47" label="上海市黄浦区" poiname="外滩"/></msg>') == "[位置] 外滩 · 上海市黄浦区（31.23, 121.47）",
      M(48, '<msg><location x="31.23" y="121.47" label="上海市黄浦区" poiname="外滩"/></msg>'))
check("名片：昵称+微信号", M(42, '<msg username="wxid_abcdefg" nickname="张三" alias="zhangsan"/>') == "[名片] 张三（微信号 zhangsan）", None)
check("公众号名片", M(42, '<msg username="gh_123" nickname="算力观察"/>') == "[公众号名片] 算力观察", None)
check("撤回", M(10002, '<sysmsg type="revokemsg"><revokemsg><replacemsg><![CDATA["李四" 撤回了一条消息]]></replacemsg></revokemsg></sysmsg>') == '[撤回] "李四" 撤回了一条消息', None)
check("媒体 XML 坏了交回上游", M(34, "<msg><voicemsg") is None, None)

# ---------- 结构化记录（wechat_cli_plus.structure / links_of） ----------
S = plus.structure
kind, d, card = S(49, 0, ART)
check("JSON：文章卡片 → link，标题、摘要、链接、来源", kind == "link" and card == 5 and d["title"] == "端到端智驾的数据闭环"
      and d["source"] == "算力观察" and d["url"].startswith("http://mp.weixin.qq.com/s?__biz=MzA5"), d)
links = plus.links_of(d, plus.format_card(ART))
check("JSON：文章链接去掉跟踪参数，卡片和正文里的只留一条", links == [{"url": "https://mp.weixin.qq.com/s?__biz=MzA5&mid=2650&idx=1&sn=abc&chksm=x",
      "kind": "article", "from": "card", "title": "端到端智驾的数据闭环"}], links)
FEED2 = FEED.replace("<nickname>", "<objectId>14000000000000000001</objectId><objectNonceId>9876_0_0_2_2_0</objectNonceId>"
                     "<username>v2_x@finder</username><nickname>") % (1, 4)
kind, d, card = S(49, 0, FEED2)
check("JSON：视频号带 object_id、nonce_id、作者、时长、封面", kind == "channels" and card == 51 and d["object_id"] == "14000000000000000001"
      and d["nonce_id"] == "9876_0_0_2_2_0" and d["author"] == "作者" and d["author_id"] == "v2_x@finder" and d["duration"] == 83
      and d["media_type"] == "video" and d["cover_url"].startswith("https://wxapp.tc.qq.com/"), d)
kind, d, card = S(49, 0, "<msg><appmsg><title>群聊的聊天记录</title><type>19</type><recorditem><![CDATA[%s]]></recorditem></appmsg></msg>" % REC)
check("JSON：合并转发逐条，里面的链接带出来", kind == "chat_record" and d["count"] == 3
      and [i["type"] for i in d["items"]] == ["text", "link", "image"]
      and plus.links_of(d, "") == [{"url": "https://mp.weixin.qq.com/s/RecLink1", "kind": "article", "from": "chat_record", "title": "一篇文章"}], d)
check("JSON：文件名、大小、扩展名", S(49, 6, "<msg><appmsg><title>Q3 财报.pdf</title><type>6</type><appattach><totallen>1572864</totallen>"
      "<fileext>pdf</fileext></appattach></appmsg></msg>") == ("file", {"name": "Q3 财报.pdf", "size": 1572864, "ext": "pdf"}, 6), None)
check("JSON：位置 x 是纬度、y 是经度", S(48, 0, '<msg><location x="31.23" y="121.47" label="上海市黄浦区" poiname="外滩"/></msg>')
      == ("location", {"name": "外滩", "label": "上海市黄浦区", "latitude": 31.23, "longitude": 121.47}, 0), None)
check("JSON：语音时长和微信转写", S(34, 0, '<msg><voicemsg voicelength="3540"/><voicetrans transtext="你好"/></msg>')
      == ("voice", {"duration": 4, "transcript": "你好"}, 0), None)
check("JSON：撤回、文本、不认识的类型", S(10002, 0, '<sysmsg type="revokemsg"><revokemsg><replacemsg>李四 撤回了一条消息</replacemsg>'
      '</revokemsg></sysmsg>')[:2] == ("revoke", {"text": "李四 撤回了一条消息"}) and S(1, 0, "你好") == ("text", {}, 0)
      and S(9999, 0, "<x/>")[0] == "unknown" and S(49, 0, "坏的<")[0] == "card", None)
quote = S(49, 0, "<msg><appmsg><title>看这个</title><type>57</type><refermsg><type>1</type><svrid>123</svrid><chatusr>wxid_l</chatusr>"
          "<displayname>赵六</displayname><content>原话</content></refermsg></appmsg></msg>")
check("JSON：引用带被引的人、编号和原话", quote == ("quote", {"reply": "看这个", "quoted": {"sender": "赵六", "sender_id": "wxid_l",
      "server_id": "123", "type": "text", "text": "原话"}}, 57), quote)
links = plus.links_of({}, "看 https://weixin.qq.com/sph/AbC123x 和 https://example.org/a。截断的 https://x.org/a... 再来 https://example.org/a")
check("JSON：正文链接分类、去重，截断的不要", [(x["kind"], x["url"], x["from"]) for x in links]
      == [("channels", "https://weixin.qq.com/sph/AbC123x", "text"), ("web", "https://example.org/a", "text")], links)

# ---------- 图片/视频（wechat_media） ----------
import base64
import struct
import types
import wechat_media as wm
import wechat_cli_plus as plus

KEY = b"a1B2c3D4e5F6g7H8"
def jpeg(n=3000, seed=0):
    body = bytes((i * 7 + seed) % 251 for i in range(n))
    return b"\xff\xd8\xff\xe0" + body + b"\xff\xd9"
def v2(plain, key=KEY, xor=0x5A, aes_size=1024, xor_size=500, magic=wm.V2):
    pad = 16 - aes_size % 16
    head = plain[:aes_size] + bytes([pad]) * pad
    tail = plain[len(plain) - xor_size:] if xor_size else b""
    return (magic + struct.pack("<II", aes_size, xor_size) + b"\x00" + wm.aes_ecb(key, head, encrypt=True)
            + plain[aes_size:len(plain) - xor_size] + bytes(b ^ xor for b in tail))

c = wm.aes_ecb(bytes(range(16)), bytes.fromhex("00112233445566778899aabbccddeeff"), encrypt=True)
check("CommonCrypto AES 对上 FIPS-197 向量", c.hex() == "69c4e0d86a7b0430d8cdb78070b4c55a", c.hex())
pic = jpeg()
check("V2 解密还原原图", wm.decrypt_dat(v2(pic), KEY, 0x5A) == pic, None)
check("V2 AES 段正好整块（多补一整块）", wm.decrypt_dat(v2(pic, aes_size=1024 - 1024 % 16), KEY, 0x5A) == pic
      and wm.decrypt_dat(v2(pic, aes_size=1000), KEY, 0x5A) == pic, None)
check("V2 没有异或段", wm.decrypt_dat(v2(pic, xor_size=0), KEY, None) == pic, None)
check("V2 密钥不对报错", _raises(lambda: wm.decrypt_dat(v2(pic), b"x" * 16, 0x5A), wm.MediaError), None)
check("V2 截断报错", _raises(lambda: wm.decrypt_dat(v2(pic)[:900], KEY, 0x5A), wm.MediaError), None)
check("V1 用固定密钥", wm.decrypt_dat(v2(pic, key=wm.V1_KEY, magic=wm.V1), None, 0x5A) == pic, None)
check("旧版整文件异或", wm.decrypt_dat(bytes(b ^ 0x33 for b in pic), None, None) == pic, None)
check("不认识的格式报错", _raises(lambda: wm.decrypt_dat(b"hello world 1234", KEY, 1), wm.MediaError), None)
samples = [v2(jpeg(2000 + i, i)) for i in range(5)] + [v2(jpeg(), xor=0x11)]
check("从缩略图末尾反推异或值（多数票）", wm.guess_xor(samples) == 0x5A, wm.guess_xor(samples))
blocks = [x[wm.HEAD:wm.HEAD + 16] for x in samples[:3]]
check("key_works 真密钥", wm.key_works(KEY, blocks), None)
check("key_works 假密钥", not wm.key_works(b"0123456789abcdef", blocks) and not wm.key_works(KEY, []), None)

# 假账号目录：Documents/xwechat_files/wxid_test_ab12/msg，kvcomm 在 Documents/app_data/net/kvcomm
docs = tmpdir() / "Documents"
msg = docs / "xwechat_files" / "wxid_test_ab12" / "msg"
chat_dir = msg / "attach" / hashlib.md5(b"g@chatroom").hexdigest()
IMG_MD5, VID_MD5 = "0123456789abcdef0123456789abcdef", "fedcba9876543210fedcba9876543210"
ts = int(time.mktime((2026, 12, 1, 9, 0, 0, 0, 0, -1)))
(chat_dir / "2026-12" / "Img").mkdir(parents=True)
for i, data in enumerate(samples[:4]):
    (chat_dir / "2026-12" / "Img" / ("%032x_t.dat" % i)).write_bytes(data)
(chat_dir / "2026-12" / "Img" / (IMG_MD5 + "_t.dat")).write_bytes(v2(pic))
(chat_dir / "2026-12" / "Img" / (IMG_MD5 + "_h.dat")).write_bytes(b"\x07\x08V2\x08\x07broken")
(msg / "video" / "2026-11").mkdir(parents=True)
(msg / "video" / "2026-11" / (VID_MD5 + ".mp4")).write_bytes(b"\x00\x00\x00\x18ftypmp42" + bytes(990))
(msg / "video" / "2026-11" / (VID_MD5 + "_thumb.jpg")).write_bytes(pic)
code = 987654321
kv = docs / "app_data" / "net" / "kvcomm"
kv.mkdir(parents=True)
(kv / ("key_%d_whatever.statistic" % code)).write_text("")
derived = hashlib.md5(b"%dwxid_test" % code).hexdigest()[:16].encode()
check("从 kvcomm + wxid 推导候选", (derived, code & 0xFF) in wm.derived_keys(msg), wm.derived_keys(msg))

saved_key_file, saved_pid = wm.KEY_FILE, wm.wechat_pid
wm.KEY_FILE = tmpdir() / "image_key.json"
wm.wechat_pid = lambda: 0
check("推导不出且微信没开：提示先开微信", _raises(lambda: wm.obtain_key(msg, lambda pid, b: KEY), wm.MediaError), None)
# 另一个账号：缩略图用推导出的密钥加密，推导成功就不用扫内存
msg2 = docs / "xwechat_files" / "wxid_other_cd34" / "msg"
(msg2 / "attach" / "h" / "2026-12" / "Img").mkdir(parents=True)
derived2 = hashlib.md5(b"%dwxid_other" % code).hexdigest()[:16].encode()
for i in range(3):
    (msg2 / "attach" / "h" / "2026-12" / "Img" / ("%032x_t.dat" % i)).write_bytes(v2(jpeg(2000 + i, i), key=derived2, xor=code & 0xFF))
check("推导出的密钥能用就不扫内存", wm.obtain_key(msg2, lambda pid, b: 1 / 0) == "推导" and wm.load_key() == (derived2, code & 0xFF),
      wm.load_key())
wm.wechat_pid = lambda: 4242
scanned = []
src = wm.obtain_key(msg, lambda pid, b: scanned.append((pid, b)) or KEY)
check("扫内存拿到密钥并保存（600，带异或值）", src == "内存" and scanned and scanned[0][0] == 4242
      and wm.load_key() == (KEY, 0x5A) and oct(wm.KEY_FILE.stat().st_mode & 0o777) == "0o600", (src, wm.load_key()))
check("扫出来的不对就不保存", _raises(lambda: wm.obtain_key(msg, lambda pid, b: b"wrongwrongwrong!"), wm.MediaError), None)
wm.KEY_FILE.write_text('{"aes": "short", "xor": 1}')
check("密钥文件内容不对当没有", wm.load_key() is None, None)
wm.KEY_FILE, wm.wechat_pid = saved_key_file, saved_pid

# 扫内存：对自己的进程扫（非 root 也能拿自己的 task），密钥只以字符串形式存在内存里
mem_key = "".join(chr(c) for c in b"Zq3xT9pLm2Wv8KdR")  # 拼出来，免得字面量之外再有副本也无妨
mem_blocks = [v2(jpeg(1200 + i, i), key=mem_key.encode())[wm.HEAD:wm.HEAD + 16] for i in range(3)]
try:
    started = time.time()
    found = wm.scan_memory(os.getpid(), mem_blocks)
    check("扫描进程内存找到密钥（%.1f 秒）" % (time.time() - started), found == mem_key.encode(), found)
except wm.MediaError as e:
    print("SKIP 扫描自身内存（%s）" % e)

check("locate 用 packed md5 找到图片（不带后缀）", wm.locate(msg, "g@chatroom", ts, ["ffff" * 8, IMG_MD5], "img")
      == "attach/%s/2026-12/Img/%s" % (chat_dir.name, IMG_MD5), None)
check("locate 视频跨到上个月", wm.locate(msg, "g@chatroom", ts, [VID_MD5], "video") == "video/2026-11/" + VID_MD5, None)
check("locate 找不到返回 None", wm.locate(msg, "other", ts, [IMG_MD5], "img") is None, None)
rel = "attach/%s/2026-12/Img/%s" % (chat_dir.name, IMG_MD5)
raw, mime = wm.image(msg, rel, False, (KEY, 0x5A))
check("image 缩略图解密", raw == pic and mime == "image/jpeg", mime)
raw, mime = wm.image(msg, rel, True, (KEY, 0x5A))
check("image 原图缺、高清坏，退回缩略图", raw == pic, None)
check("image 没密钥报错", _raises(lambda: wm.image(msg, rel, False, None), wm.MediaError), None)
check("image 拒绝越界路径", _raises(lambda: wm.image(msg, "attach/../../etc/x", False, (KEY, 0)), wm.MediaError)
      and _raises(lambda: wm.image(msg, rel + "/../x", False, (KEY, 0)), wm.MediaError), None)
check("video 缩略图和文件", wm.video(msg, "video/2026-11/" + VID_MD5, True) == (pic, "image/jpeg")
      and wm.video(msg, "video/2026-11/" + VID_MD5, False).name == VID_MD5 + ".mp4", None)

# 表情：只放行腾讯域名，跳转也不能出去
check("表情地址白名单", wm.sticker_allowed("http://vweixinf.tc.qq.com/110/20401/stodownload?m=abc")
      and wm.sticker_allowed("https://mmbiz.qpic.cn/x.gif")
      and not any(wm.sticker_allowed(u) for u in ("http://qq.com.evil.example/x", "http://127.0.0.1/x", "file:///etc/passwd",
                                                  "http://x.qq.com:8080/x", "http://u:p@x.qq.com/x", "ftp://x.qq.com/x", "http://evilqq.com/x")), None)
STICKER_XML = ('<msg><emoji fromusername="a" type="2" md5="m" cdnurl="http://vweixinf.tc.qq.com/110/s?m=abc&amp;filekey=k" '
               'thumburl="http://mmbiz.qpic.cn/t.png" encrypturl="http://evil.example/e"/></msg>')
tok = wm.sticker_token(STICKER_XML)
check("表情标记：原图在前、缩略图在后、&amp; 还原", base64.urlsafe_b64decode(tok + "=" * (-len(tok) % 4)).decode()
      == "http://vweixinf.tc.qq.com/110/s?m=abc&filekey=k\nhttp://mmbiz.qpic.cn/t.png", tok)
check("表情地址都不合规就不附标记", wm.sticker_token('<emoji cdnurl="http://127.0.0.1:8765/api/state"/>') is None, None)
gif = b"GIF89a" + bytes(40)
fetched = []
saved_fetch = wm.fetch
wm.fetch = lambda url: fetched.append(url) or (b"<html>not an image" if "vweixinf" in url else gif)
check("表情原图不是图片就用缩略图", wm.sticker(tok) == (gif, "image/gif") and len(fetched) == 2, fetched)
check("表情标记被改成别的地址也不取", _raises(lambda: wm.sticker(base64.urlsafe_b64encode(b"http://127.0.0.1/x").decode()), wm.MediaError)
      and _raises(lambda: wm.sticker("../../etc"), wm.MediaError), None)
try:
    wm._SameHosts().redirect_request(None, None, 302, "Found", {}, "http://127.0.0.1/secret")
    check("跳转到腾讯以外被拦", False)
except wm.MediaError:
    check("跳转到腾讯以外被拦", True)
# 视频缩略图万一是加密的 .dat，也能用图片密钥解
(msg / "video" / "2026-11" / ("e" * 32 + "_thumb.jpg")).write_bytes(v2(pic))
check("加密的视频缩略图用图片密钥解", wm.video(msg, "video/2026-11/" + "e" * 32, True, (KEY, 0x5A)) == (pic, "image/jpeg"), None)

# 文件：只认消息当月前后、名字完全一样的；标记被篡改成路径穿越一律拒
(msg / "file" / "2026-12").mkdir(parents=True)
(msg / "file" / "2026-12" / "Q3 财报.pdf").write_bytes(b"%PDF-1.7 fake")
(msg / "file" / ".secret").write_text("x")
ftok = wm.file_token(msg, ts, " Q3 财报.pdf ")
check("文件标记往返", ftok and ftok.startswith("2026-12/") and wm.file_path(msg, ftok).name == "Q3 财报.pdf", ftok)
check("文件名带路径不认", wm.file_token(msg, ts, "../Q3 财报.pdf") is None and wm.file_token(msg, ts, "") is None, None)
check("篡改的文件标记被拒", all(_raises(lambda t=t: wm.file_path(msg, t), wm.MediaError) for t in (
    "2026-12/" + wm._b64("../../db_storage/x.db"), "2026-12/" + wm._b64(".secret"), "../x/" + wm._b64("a"),
    "2026-12/" + wm._b64("a/b"), "2026-12/" + wm._b64("不存在.pdf"), "2026-12/!!")), None)

# 语音：SILK → WAV，用假的 pysilk 验证去掉 0x02 前缀、包成 WAV
class FakeSilk(types.ModuleType):
    def decode(self, src, dst, rate):
        self.seen = (src.read(), rate)
        dst.write(b"\x01\x00" * 2400)
fake_silk = FakeSilk("pysilk")
sys.modules["pysilk"] = fake_silk
wav = wm.silk_to_wav(b"\x02#!SILK_V3payload")
import wave as wave_mod, io as io_mod
with wave_mod.open(io_mod.BytesIO(wav)) as w:
    params = (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes())
check("语音去掉 0x02 前缀再解码，包成 24k 单声道 WAV", fake_silk.seen == (b"#!SILK_V3payload", 24000) and params == (1, 2, 24000, 2400), params)
check("不是 SILK 报错", _raises(lambda: wm.silk_to_wav(b"RIFFxxxx"), wm.MediaError), None)
del sys.modules["pysilk"]

# 文件传输助手不在通讯录时也能按名字找到
fake_contacts = types.SimpleNamespace(resolve_username=lambda name, cache, d: {"群A": "a@chatroom"}.get(name))
plus.install_contacts(fake_contacts)
check("会话名兜底：文件传输助手 → filehelper，其余照上游", fake_contacts.resolve_username("文件传输助手", None, None) == "filehelper"
      and fake_contacts.resolve_username("群A", None, None) == "a@chatroom" and fake_contacts.resolve_username("没有", None, None) is None, None)
check("会话名兜底：企业微信的 username 原样认，文件夹入口不认", fake_contacts.resolve_username("ww_2_1_7@qy_u", None, None) == "ww_2_1_7@qy_u"
      and fake_contacts.resolve_username("ww1_1@qy_g", None, None) == "ww1_1@qy_g"
      and fake_contacts.resolve_username("brandsessionholder", None, None) is None, None)

# wechat_cli_plus.install_media：在上游拼好的行尾附标记
import sqlite3
dbp = tmpdir() / "message_0.db"
table = "Msg_" + hashlib.md5(b"g@chatroom").hexdigest()
with sqlite3.connect(dbp) as conn:
    conn.execute(f"CREATE TABLE [{table}] (local_id INTEGER, server_id INTEGER, packed_info_data BLOB)")
    conn.execute(f"INSERT INTO [{table}] VALUES (7, 0, ?)", (b"\x0a\x02\x08\x01\x12\x22\x0a\x20" + IMG_MD5.encode(),))
    conn.execute(f"INSERT INTO [{table}] VALUES (8, 0, ?)", (b"",))
    conn.execute(f"INSERT INTO [{table}] VALUES (11, -5764607523034234880, NULL)")
fake = types.SimpleNamespace(
    _build_history_line=lambda row, ctx, *a, **k: (row[2], "[2026-12-01 09:00] 张三: [图片]"),
    _build_search_entry=lambda row, ctx, *a, **k: None,
    _is_safe_msg_table_name=lambda t: t.startswith("Msg_") and len(t) == 36,
    decompress_content=lambda c, ct: c)
plus.install_media(fake, lambda: msg)
ctx = {"username": "g@chatroom", "db_path": str(dbp), "table_name": table}
line = fake._build_history_line((7, 3, ts, 1, "<msg><img/></msg>", 0), ctx, {}, {}, None)[1]
check("图片行尾附 ⟦img:…⟧", line == "[2026-12-01 09:00] 张三: [图片] ⟦img:%s⟧" % rel, line)
line = fake._build_history_line((8, 43, ts, 1, '<msg><videomsg md5="%s"/></msg>' % VID_MD5, 0), ctx, {}, {}, None)[1]
check("packed 里没有时用 XML 里的 md5", line.endswith(" ⟦video:video/2026-11/%s⟧" % VID_MD5), line)
line = fake._build_history_line((10, 47, ts, 1, STICKER_XML, 0), ctx, {}, {}, None)[1]
check("表情行尾附 ⟦sticker:…⟧", line.endswith(" ⟦sticker:%s⟧" % tok), line)
line = fake._build_history_line((11, 34, ts, 1, '<msg><voicemsg voicelength="3000"/></msg>', 0), ctx, {}, {}, None)[1]
check("语音行尾附 ⟦voice:server_id⟧（负数也行）", line.endswith(" ⟦voice:-5764607523034234880⟧"), line)
line = fake._build_history_line((8, 34, ts, 1, "", 0), ctx, {}, {}, None)[1]
check("server_id 为 0 的语音不附", "⟦" not in line, line)
FILE_XML = "wxid_z:\n<msg><appmsg><title>Q3 财报.pdf</title><type>6</type></appmsg></msg>"
line = fake._build_history_line((12, 49 | (6 << 32), ts, 1, FILE_XML, 0), ctx, {}, {}, None)[1]
check("本机有的文件附 ⟦file:年-月/…⟧", line.endswith(" ⟦file:%s⟧" % ftok), line)
line = fake._build_history_line((13, 49, ts, 1, FILE_XML.replace("Q3 财报", "不在本机"), 0), ctx, {}, {}, None)[1]
check("本机没有的文件附 ⟦absent:file⟧", line.endswith(" ⟦absent:file⟧"), line)
# 当月前后没有：先找这个会话的其他月份，再查 hardlink.db
OLD_MD5, HL_MD5, HL_FILE_MD5, HL_CONTENT = "1" * 32, "2" * 32, "3" * 32, "4" * 32
(chat_dir / "2026-08" / "Img").mkdir(parents=True)
(chat_dir / "2026-08" / "Img" / (OLD_MD5 + "_t.dat")).write_bytes(v2(pic))
other = msg / "attach" / ("a" * 32) / "2026-10" / "Img"
other.mkdir(parents=True)
(other / (HL_MD5 + "_h.dat")).write_bytes(v2(pic))
(msg / "file" / "2026-07").mkdir(parents=True)
(msg / "file" / "2026-07" / "报告(1).docx").write_bytes(b"docx")
check("其他月份：默认不找，all_months 找得到", wm.locate(msg, "g@chatroom", ts, [OLD_MD5], "img") is None
      and wm.locate(msg, "g@chatroom", ts, [OLD_MD5], "img", all_months=True) == "attach/%s/2026-08/Img/%s" % (chat_dir.name, OLD_MD5), None)
check("文件其他月份", wm.file_token(msg, ts, "报告(1).docx") is None
      and wm.file_token(msg, ts, "报告(1).docx", all_months=True) == "2026-07/" + wm._b64("报告(1).docx"), None)
check("hardlink 行 → 标记", wm.from_hardlink(msg, "img", HL_MD5 + "_h.dat", "a" * 32, "2026-10") == "attach/%s/2026-10/Img/%s" % ("a" * 32, HL_MD5)
      and wm.from_hardlink(msg, "file", "报告(1).docx", "2026-07", "") == "2026-07/" + wm._b64("报告(1).docx")
      and wm.from_hardlink(msg, "video", VID_MD5 + ".mp4", "2026-11", "") == "video/2026-11/" + VID_MD5
      and wm.from_hardlink(msg, "video", VID_MD5 + ".jpg", "2026-11", "") == "video/2026-11/" + VID_MD5, None)
check("hardlink 行目录不对就不认", wm.from_hardlink(msg, "img", HL_MD5 + ".dat", "../..", "2026-10") is None
      and wm.from_hardlink(msg, "file", "../x", "2026-07", "") is None and wm.from_hardlink(msg, "file", "报告(1).docx", "..", "") is None, None)
# 照微信 4.2 的 hardlink.db：_v4 表，md5 列是内容 md5，和文件名里的 md5 不是同一个
def hardlink_db(version):
    path = tmpdir() / "hardlink.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE dir2id(username TEXT PRIMARY KEY)")
        conn.executemany("INSERT INTO dir2id (rowid, username) VALUES (?, ?)", [(1, "a" * 32), (2, "2026-10"), (3, "2026-07")])
        for t in ("image", "video", "file"):
            conn.execute(f"CREATE TABLE {t}_hardlink_info_{version}(md5_hash INTEGER, md5 TEXT, type INTEGER, file_name TEXT, file_size INTEGER, "
                         "modify_time INTEGER, dir1 INTEGER, dir2 INTEGER, _rowid_ INTEGER PRIMARY KEY ASC, extra_buffer BLOB)")
        conn.execute(f"INSERT INTO image_hardlink_info_{version} (md5, type, file_name, dir1, dir2) VALUES (?, 2, ?, 1, 2)", (HL_CONTENT, HL_MD5 + "_h.dat"))
        conn.execute(f"INSERT INTO file_hardlink_info_{version} (md5, type, file_name, dir1, dir2) VALUES (?, 1, ?, 3, 0)", (HL_FILE_MD5, "报告(1).docx"))
    return path
hl = hardlink_db("v4")
fake2 = types.SimpleNamespace(**{k: getattr(fake, k) for k in ("_is_safe_msg_table_name", "decompress_content")},
                              _build_history_line=lambda row, ctx, *a, **k: (row[2], "x: [消息]"),
                              _build_search_entry=lambda row, ctx, *a, **k: None)
plus.ROUTES.clear()
plus.install_media(fake2, lambda: msg, lambda: str(hl))
H = lambda local_id, t, content: fake2._build_history_line((local_id, t, ts, 1, content, 0), ctx, {}, {}, None)[1]
check("图片：其他月份兜底", H(20, 3, '<msg><img md5="%s"/></msg>' % OLD_MD5).endswith("⟦img:attach/%s/2026-08/Img/%s⟧" % (chat_dir.name, OLD_MD5)), None)
check("图片：hardlink 按内容 md5 找到别的会话目录里的文件", H(21, 3, '<msg><img md5="%s"/></msg>' % HL_CONTENT).endswith("⟦img:attach/%s/2026-10/Img/%s⟧" % ("a" * 32, HL_MD5)), None)
check("文件：<md5> 标签走 hardlink 找到改过名的文件", H(22, 49, "<msg><appmsg><title>报告.docx</title><type>6</type><appattach><md5>%s</md5></appattach></appmsg></msg>" % HL_FILE_MD5)
      .endswith("⟦file:2026-07/%s⟧" % wm._b64("报告(1).docx")), None)
check("都找不到附 ⟦absent:img⟧", H(23, 3, '<msg><img md5="%s"/></msg>' % ("9" * 32)).endswith(" ⟦absent:img⟧"), None)
check("没找到的记下编号和 md5 给探针", any(m["kind"] == "img" and m["local_id"] == 23 and "9" * 32 in m["md5s"] for m in plus.MISSES), plus.MISSES)
check("记下每类靠哪步找到", plus.ROUTES == {"img:其他月份": 1, "img:hardlink": 1, "file:hardlink": 1, "img:没找到": 1}, dict(plus.ROUTES))
fake4 = types.SimpleNamespace(**vars(fake2))
fake4._build_history_line = lambda row, ctx, *a, **k: (row[2], "x: [消息]")
plus.install_media(fake4, lambda: msg, lambda: str(hardlink_db("v3")))
line = fake4._build_history_line((24, 3, ts, 1, '<msg><img md5="%s"/></msg>' % HL_MD5, 0), ctx)[1]
check("hardlink：文件名里的 md5 也认、旧版 _v3 表也认", line == "x: [消息] ⟦img:attach/%s/2026-10/Img/%s⟧" % ("a" * 32, HL_MD5), line)
fake3 = types.SimpleNamespace(**vars(fake2))
fake3._build_history_line = lambda row, ctx, *a, **k: (row[2], "x: [消息]")
plus.install_media(fake3, lambda: msg, lambda: str(tmpdir() / "不存在" / "x.db"))
check("hardlink.db 打不开就跳过这一步", fake3._build_history_line((21, 3, ts, 1, '<msg><img md5="%s"/></msg>' % HL_MD5, 0), ctx)[1] == "x: [消息] ⟦absent:img⟧", None)
# 视频号：标记里本机缓存的封面在前、XML 里腾讯的封面地址在后，别的域名不要
import re
from datetime import datetime
feed_thumb = wm.finder_thumb(msg, chat_dir.name, 30, ts)
feed_thumb.parent.mkdir(parents=True)
feed_thumb.write_bytes(pic)
found = re.search(r" ⟦finder:([\w-]+)⟧$", H(30, 49 | (51 << 32), FEED % (1, 4)))
feed_token = found.group(1) if found else ""
check("视频号：标记里本机封面在前、只留腾讯的地址", wm._unb64(feed_token).split("\n") == [
    "cache:%s/%s/30_%d" % (datetime.fromtimestamp(ts).strftime("%Y-%m"), chat_dir.name, ts),
    "https://wxapp.tc.qq.com/251/20304/c?encfilekey=a&token=b"], feed_token)
check("视频号：缩略图用本机那张", feed_token and wm.finder(msg, feed_token) == (pic, "image/jpeg"), None)
check("视频号：本机没有、地址也不是腾讯的就不附", "⟦" not in H(31, 49, (FEED % (1, 4)).replace("https://wxapp.tc.qq.com", "http://evil.example")), None)
check("视频号：标记里的路径不合规就不认", _raises(lambda: wm.finder(msg, wm._b64("cache:../../x/30_1")), wm.MediaError)
      and _raises(lambda: wm.finder(msg, "短"), wm.MediaError), None)
line = fake._build_history_line((9, 1, ts, 1, "文字", 0), ctx, {}, {}, None)[1]
check("文字消息不附标记", "⟦" not in line, line)
check("search 返回 None 照旧", fake._build_search_entry((7, 3, ts, 1, "", 0), ctx) is None, None)

# 调用方式：只有装在虚拟环境里的 Python 版才走增强入口
venv = tmpdir()
(venv / "bin").mkdir()
(venv / "bin" / "wechat-cli").write_text("")
(venv / "bin" / "python").write_text("")
check("非虚拟环境直接调用", pipeline.cli_argv(str(venv / "bin" / "wechat-cli")) == [str(venv / "bin" / "wechat-cli")], None)
(venv / "pyvenv.cfg").write_text("")
check("虚拟环境走 wechat_cli_plus", pipeline.cli_argv(str(venv / "bin" / "wechat-cli")) == [str(venv / "bin" / "python"), str(pipeline.PLUS)], None)
check("stub 直接调用", pipeline.cli_argv(STUB) == [STUB], None)

# 真包集成：项目 .venv 在时，验证替换确实接进了上游的格式化，且入口能避开根目录的同名 wechat_cli.py
import subprocess
vpy = Path(PROJ) / ".venv" / "bin" / "python"
if vpy.is_file():
    probe = (
        "import sys; sys.path.insert(0, %r)\n"
        "import wechat_cli_plus as plus\n"
        "sys.path[:] = [p for p in sys.path if p != %r]\n"
        "from wechat_cli.core import messages as m\n"
        "plus.install(m)\n"
        "s, t = m._format_message_text(1, 49, %r, False, 'gh_x', '算力观察', {}, lambda u, n: u)\n"
        "print(t)\n"
        "s, t = m._format_message_text(2, 34, 'wxid_z:\\n<msg><voicemsg voicelength=\"2100\"/></msg>', True, 'g@chatroom', '群', {}, lambda u, n: u)\n"
        "print(repr((s, t)))\n" % (PROJ, PROJ, ART))
    out = subprocess.run([str(vpy), "-c", probe], capture_output=True, text=True, cwd="/")
    check("真包：替换后卡片带链接", "mp.weixin.qq.com/s?__biz=MzA5" in out.stdout, out.stdout + out.stderr)
    check("真包：群里的语音不再贴 XML", "('wxid_z', '[语音] 2 秒')" in out.stdout, out.stdout + out.stderr)
    out = subprocess.run([str(vpy), str(Path(PROJ) / "wechat_cli_plus.py"), "--version"], capture_output=True, text=True, cwd=PROJ)
    check("真包：入口在项目目录里也能启动", "0.2.4" in out.stdout, out.stdout + out.stderr)
    # 上游真实的 _build_history_line 签名和行格式，配上标记
    probe = (
        "import sys; sys.path.insert(0, %r)\n"
        "import wechat_cli_plus as plus\n"
        "from pathlib import Path\n"
        "sys.path[:] = [p for p in sys.path if p != %r]\n"
        "from wechat_cli.core import messages as m\n"
        "plus.install(m); plus.install_media(m, lambda: Path(%r))\n"
        "ctx = {'query': 'g', 'username': 'g@chatroom', 'display_name': '群', 'db_path': %r, 'table_name': %r, 'is_group': True}\n"
        "print(m._build_history_line((7, 3, %d, 0, 'wxid_z:\\n<msg><img length=\"2048\"/></msg>', 0), ctx, {}, {}, lambda u, n: u)[1])\n"
        % (PROJ, PROJ, str(msg), str(dbp), table, ts))
    out = subprocess.run([str(vpy), "-c", probe], capture_output=True, text=True, cwd="/")
    check("真包：图片行带大小和 ⟦img:…⟧", out.stdout.strip().endswith("[图片]（2.0 KB） ⟦img:%s⟧" % rel), out.stdout + out.stderr)
    # 结构化模式：同样的行换成记录，发送者、会话、媒体都从上游真实函数来；原来那一行原样留在 _line（不带标记）
    probe = (
        "import sys, json; sys.path.insert(0, %r)\n"
        "import wechat_cli_plus as plus\n"
        "from pathlib import Path\n"
        "sys.path[:] = [p for p in sys.path if p != %r]\n"
        "from wechat_cli.core import messages as m\n"
        "plus.install(m); plus.install_media(m, lambda: Path(%r), structured=True)\n"
        "ctx = {'query': 'g', 'username': 'g@chatroom', 'display_name': '群', 'db_path': %r, 'table_name': %r, 'is_group': True}\n"
        "rows = [(7, 3, %d, 0, 'wxid_z:\\n<msg><img length=\"2048\"/></msg>', 0), (20, 49, %d, 0, 'wxid_z:\\n' + %r, 0),\n"
        "        (21, 1, %d, 0, 'wxid_z:\\n看 https://example.org/x', 0)]\n"
        "for row in rows:\n"
        "    print(json.dumps(m._build_history_line(row, ctx, {'wxid_z': '张三'}, {}, lambda u, n: n.get(u, u))[1], ensure_ascii=False))\n"
        % (PROJ, PROJ, str(msg), str(dbp), table, ts, ts, ART, ts))
    out = subprocess.run([str(vpy), "-c", probe], capture_output=True, text=True, cwd="/")
    try:
        img_r, link_r, text_r = [json.loads(x) for x in out.stdout.splitlines()]
    except ValueError:
        img_r = link_r = text_r = {}
    check("真包 JSON：图片记录带发送者、会话、本机文件，_line 不带标记", img_r.get("id") == "g@chatroom:7" and img_r.get("type") == "image"
          and img_r.get("sender") == {"id": "wxid_z", "name": "张三"} and img_r.get("chat") == {"id": "g@chatroom", "name": "群", "kind": "group"}
          and img_r.get("media") == {"kind": "image", "available": True, "_ref": {"k": "img", "p": rel}}
          and img_r.get("_line", "").endswith("张三: [图片]（2.0 KB）") and img_r.get("schema") == "wechat-message/1", out.stdout + out.stderr)
    check("真包 JSON：文章卡片和正文链接", link_r.get("type") == "link" and link_r["link"]["source"] == "算力观察"
          and link_r["links"][0]["kind"] == "article" and text_r.get("links") == [{"url": "https://example.org/x", "kind": "web", "from": "text"}]
          and text_r.get("text") == "看 https://example.org/x", (link_r, text_r))
else:
    print("SKIP 真包集成（项目里没有 .venv，先运行 ./install.sh）")

# ---------- destinations ----------
# 避免真实 keychain / 网络
dest.gateway.keychain_token = lambda gw, token=None: "T" * 40
dest.gateway.upload_token = lambda gw: "T" * 40
sent = []
class FakeResp:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *a): return False
def fake_urlopen(req, timeout=None):
    sent.append({"url": req.full_url, "headers": {k.lower(): v for k, v in req.header_items()}, "body": req.data})
    return FakeResp()
dest.urlopen = fake_urlopen
gw_calls = []
dest.gateway.request = lambda gw, token, path, body=None: (gw_calls.append((gw, path, body)) or {"batch_id": body["batch_id"], "total": len(body["urls"])})

store = dest.DestinationStore(tmpdir() / "destinations.json")
r = store.add({"name": "我的bot", "type": "webhook", "url": "https://bot.example/hook",
               "content": "records", "bearer": "THEIR"})
A, A_SECRET = r["id"], r["secret"]
check("add webhook 返回 secret", bool(A_SECRET), r)
check("destinations.json 权限 600", oct(os.stat(store.path).st_mode & 0o777) == "0o600", oct(os.stat(store.path).st_mode))
pub = store.public()
check("public 不含 secret/bearer", "secret" not in json.dumps(pub) and "THEIR" not in json.dumps(pub), pub)
r2 = store.add({"name": "链接站", "type": "webhook", "url": "https://links.example/h", "content": "links"})
B_SECRET = r2["secret"]
r3 = store.add({"name": "前哨", "type": "qianshao", "gateway": "https://ingest.example.org", "content": "links", "password": "P" * 40})
check("add qianshao", store.public()[-1]["type"] == "qianshao", store.public()[-1])
check("qianshao 不收结构化 JSON", _raises(lambda: store.add({"name": "x", "type": "qianshao", "gateway": "https://g.example",
      "content": "records"}), dest.DestinationError), None)
check("旧的「全文」格式不再收（和结构化 JSON 重复）", _raises(lambda: store.add({"name": "x", "type": "webhook",
      "url": "https://x.example/h", "content": "messages"}), dest.DestinationError), None)

session = {"chat": "群A", "username": "a@chatroom"}
one = {"schema": "wechat-message/1", "id": "a@chatroom:5", "type": "text", "text": "文章 https://mp.weixin.qq.com/s/abcDEF123",
       "_line": "[..] 张三: 文章", "media": {"kind": "image", "available": True, "_ref": {"k": "img", "p": "secret/path"}}}
msgs = [{"time": "2026-12-01 09:03", "sender": "张三", "text": "文章 https://mp.weixin.qq.com/s/abcDEF123", "raw": "[..] 张三: 文章 ...",
         "record": one}]
sent.clear(); gw_calls.clear()
all_ids = [d["id"] for d in store.public()]
results = store.deliver_to(all_ids + ["gone"], session, msgs, STUB)
check("按组选的目的地各投一次，删掉的跳过", len(results) == 3 and all(x["ok"] for x in results), results)
check("只投选中的那几个", [x["id"] for x in store.deliver_to([all_ids[1]], session, msgs, STUB)] == [all_ids[1]], None)
hook_a = next(x for x in sent if x["url"] == "https://bot.example/hook")
body_a = json.loads(hook_a["body"])
check("webhook 结构化 JSON：带 schema 和记录，不带本机路径", body_a["schema"] == "wechat-message/1" and body_a["messages"][0]["id"] == "a@chatroom:5"
      and "_line" not in body_a["messages"][0] and body_a["messages"][0]["media"] == {"kind": "image", "available": True}
      and "secret/path" not in json.dumps(body_a) and body_a["session"]["username"] == "a@chatroom", body_a)
check("webhook 带 bearer", hook_a["headers"].get("authorization") == "Bearer THEIR", hook_a["headers"])
sig = "sha256=" + hmac.new(A_SECRET.encode(), hook_a["body"], hashlib.sha256).hexdigest()
check("webhook 签名可校验", hook_a["headers"].get("x-wechat-signature") == sig, hook_a["headers"])
hook_b = next(x for x in sent if x["url"] == "https://links.example/h")
body_b = json.loads(hook_b["body"])
check("webhook links 模式只发链接", body_b.get("links") == ["https://mp.weixin.qq.com/s/abcDEF123"] and "messages" not in body_b, body_b)
check("qianshao 收到链接批次", gw_calls and gw_calls[0][2]["urls"] == ["https://mp.weixin.qq.com/s/abcDEF123"], gw_calls)

# 前哨的口令在钥匙串里读不到（security 命令失败，CalledProcessError）：记成一次失败的投递，不往外抛——
# 抛出去 HTTP 连接就断了，页面什么都收不到；提示是中文，不带命令输出
real_upload_token = dest.gateway.upload_token
def no_token(gw):
    raise subprocess.CalledProcessError(44, ["/usr/bin/security", "find-generic-password", "-w"], stderr="SECRET-keychain-output")
dest.gateway.upload_token = no_token
try:
    try:
        lost = store.deliver_to([r3["id"]], session, msgs, STUB)
        lost_test = store.test(r3["id"], STUB)
    except Exception as e:
        lost = lost_test = repr(e)
finally:
    dest.gateway.upload_token = real_upload_token
check("前哨口令读不到：投递记成失败（ok=False、中文提示、不带命令输出），不抛", isinstance(lost, list) and len(lost) == 1 and lost[0]["ok"] is False
      and "口令" in lost[0]["detail"] and "SECRET" not in lost[0]["detail"] and "CalledProcessError" not in lost[0]["detail"], lost)
check("前哨口令读不到：「发测试」也一样，最近一次投递记进目的地的状态", isinstance(lost_test, dict) and lost_test["ok"] is False and "口令" in lost_test["detail"]
      and next(d for d in store.public() if d["id"] == r3["id"])["last"]["ok"] is False, lost_test)

sent.clear()
store.delete(r2["id"])
check("delete 生效", len(store.public()) == 2, store.public())
tr = store.test(A, STUB)
check("test webhook 成功", tr["ok"] and sent and json.loads(sent[-1]["body"])["event"] == "wechat-test", tr)

# ---------- monitor（监控组） ----------
P = monitor.passes
rtext = lambda text, **kw: {"type": "text", "text": text, "links": [], "sender": {"id": "wxid_z", "name": "张三"}, **kw}
check("过滤：不选类型全要；「链接」也包括正文带链接的；「其他」是认不出归类的",
      P({}, rtext("hi")) and P({"types": ["link"]}, rtext("看", links=[{"url": "https://x.org", "kind": "web"}]))
      and not P({"types": ["link"]}, rtext("hi")) and P({"types": ["other"]}, rtext("", type="emoji"))
      and not P({"types": ["other"]}, rtext("hi")) and P({"types": ["channels"]}, rtext("", type="channels")), None)
check("过滤：包含任一关键词（不分大小写，链接标题也算），排除词一票否决",
      P({"include": ["gpu", "芯片"]}, rtext("新 GPU 配额")) and not P({"include": ["芯片"]}, rtext("hi"))
      and P({"include": ["端到端"]}, rtext("看", links=[{"url": "u", "title": "端到端方案"}]))
      and not P({"include": ["GPU"], "exclude": ["广告"]}, rtext("GPU 广告")), None)
check("过滤：只看这些人（备注名或微信号都行）", P({"senders": ["张三"]}, rtext("hi")) and P({"senders": ["wxid_z"]}, rtext("hi"))
      and not P({"senders": ["李四"]}, rtext("hi")), None)

def tick(mon, now=None):
    """不等间隔，这一轮就查（刷新间隔另有测试）。"""
    mon.last_run.clear()
    mon._tick(now)

class RecordingStore:
    def __init__(self): self.calls = []; self.fail = False
    def public(self): return [{"id": "d1"}, {"id": "d2"}]
    def deliver_to(self, ids, session, messages, cli):
        self.calls.append((tuple(ids), [x["text"] for x in messages]))
        return [{"id": i, "name": "目的地" + i, "ok": not self.fail, "detail": "ok"} for i in ids]

class FakeArchive:
    def __init__(self): self.added = []
    def add(self, records): self.added += [(r["id"], r["monitor"]["name"]) for r in records]
archives = {}

rec = RecordingStore()
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": 1000}],
           "history": {"群A": {"username": "a@chatroom", "messages": []}}})
m = monitor.Monitor(STUB, rec, tmpdir() / "monitor-state.json", archive_for=lambda g: archives.setdefault(g["name"], FakeArchive()))
g1 = m.save_group({"name": "情报", "chats": ["a@chatroom"], "destinations": ["d1", "gone"]})
check("新建监控组：默认存 JSON、自动下视频号、没开；删掉的目的地不记", g1["archive"] and g1["channels"] and not g1["running"]
      and g1["destinations"] == ["d1"] and g1["types"] == [] and g1["include"] == [], g1)
check("组名不能空、不能重名；改不存在的组报错", _raises(lambda: m.save_group({"name": " "}), ValueError)
      and _raises(lambda: m.save_group({"name": "情报"}), ValueError) and _raises(lambda: m.save_group({"id": "x", "name": "y"}), ValueError), None)
check("关键词可以是逗号隔开的一段字，去空去重", m.save_group({"id": g1["id"], "name": "情报", "chats": ["a@chatroom"], "destinations": ["d1"],
      "include": "芯片，GPU,芯片, "})["include"] == ["芯片", "GPU"], None)
g1 = m.save_group({"id": g1["id"], "name": "情报", "chats": ["a@chatroom"], "destinations": ["d1"]})
check("没有会话的组不能开", _raises(lambda: m.set_running(m.save_group({"name": "空"})["id"], True), ValueError), None)
m.set_running(g1["id"], True)
m.request_stop(remember=False)  # 下面手动调 _tick，不让后台线程插手
tick(m)
check("第一次轮询只把高水位对齐到现在，不把历史当新消息", m.marks[g1["id"] + "/a@chatroom"]["ts"] == 1000 and not rec.calls, m.marks)
newest = monitor.line_time("2026-12-01 09:11")
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": newest}],
           "history": {"群A": {"username": "a@chatroom",
                               "messages": ["[2026-12-01 09:03] 张三: 旧", "[2026-12-01 09:10] 李四: 新1", "[2026-12-01 09:11] 王五: 新2"]}}})
m.marks[g1["id"] + "/a@chatroom"]["ts"] = monitor.line_time("2026-12-01 09:05")
tick(m)
check("只发高水位之后的新消息，只发给组选的目的地", rec.calls[-1] == (("d1",), ["新1", "新2"]), rec.calls)
check("每组每会话记已转发条数", m.stats[g1["id"] + "/a@chatroom"]["forwarded"] == 2, m.stats)
check("存进这个组的 JSONL，记录带上组", archives["情报"].added == [("a@chatroom:2", "情报"), ("a@chatroom:3", "情报")], archives)
before = len(rec.calls)
tick(m)
check("无变化不再投递", len(rec.calls) == before, rec.calls)
rec.fail = True
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": monitor.line_time("2026-12-01 09:20")}],
           "history": {"群A": {"username": "a@chatroom", "messages": ["[2026-12-01 09:20] 张三: 待重试"]}}})
tick(m)
rec.fail = False
tick(m)
check("失败后下轮重试同一条，JSONL 只存一次", rec.calls[-1] == (("d1",), ["待重试"]) and archives["情报"].added[-1] == ("a@chatroom:1", "情报")
      and archives["情报"].added.count(("a@chatroom:1", "情报")) == 1, (rec.calls[-2:], archives["情报"].added))
check("失败那轮不计数，重试成功只计一次", m.stats[g1["id"] + "/a@chatroom"]["forwarded"] == 3, m.stats)
check("分组状态记在这个组的高水位里", m.marks[g1["id"] + "/a@chatroom"].get("group", {}).get("id") == "a@chatroom:1", None)
check("监控要结构化记录", Path(STATE + ".argv").read_text().splitlines()[-1].endswith('"json"]'), None)

# 同一个会话在两个组：各按各的过滤、目的地、开关
g2 = m.save_group({"name": "只要链接", "chats": ["a@chatroom"], "destinations": ["d2"], "types": ["link"], "archive": False, "channels": False})
m.set_running(g2["id"], True)
m.request_stop(remember=False)
tick(m)  # g2 第一次：对齐高水位
link_rec = {"schema": "wechat-message/1", "id": "a@chatroom:50", "type": "text", "text": "看 https://weixin.qq.com/sph/AbC123x",
            "sender": {"id": "", "name": "张三"},
            "links": [{"url": "https://weixin.qq.com/sph/AbC123x", "kind": "channels", "from": "text"}],
            "_line": "[2026-12-01 09:40] 张三: 看 https://weixin.qq.com/sph/AbC123x"}
class FakeJobs:
    def __init__(self): self.texts = []
    def add(self, text):
        self.texts.append(text)
        return text.count("sph/")
m.channels = jobs_seen = FakeJobs()
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": monitor.line_time("2026-12-01 09:41")}],
           "history": {"群A": {"username": "a@chatroom", "messages": [link_rec, "[2026-12-01 09:41] 李四: 没链接"]}}})
tick(m)
check("两个组各自投：情报全要，只要链接的组只发带链接的那条", (("d1",), ["看 https://weixin.qq.com/sph/AbC123x", "没链接"]) in rec.calls
      and (("d2",), ["看 https://weixin.qq.com/sph/AbC123x"]) in rec.calls, rec.calls[-2:])
check("视频号分享链接：开了自动下载的组排一次，关了的不排；关了存 JSON 的组不存", jobs_seen.texts == ["https://weixin.qq.com/sph/AbC123x"]
      and "只要链接" not in archives, (jobs_seen.texts, list(archives)))
check("活动记录带组名", any(a["group_name"] == "只要链接" for a in m.activity), m.activity[-2:])
st = m.status()
check("status：每组带开关、转发数；监控中时 watched 是在跑的组的会话", [(g["name"], g["running"]) for g in st["groups"]]
      == [("情报", False), ("空", False), ("只要链接", False)] and st["poll_sec"] == 30 and monitor.TICK_SEC == 5 and all(g["poll_sec_effective"] == 30 for g in st["groups"]) and "last_check" in st, st["groups"])
m.channels = None

# 全部开始 / 暂停、重启后接着监控
m.start()
m2 = monitor.Monitor(STUB, rec, m.state_path)
m2.resume()
resumed = m2.running()
m2.request_stop(); m.request_stop()
check("「全部开始」只开有会话的组；重启后接着监控", resumed and [g["running"] for g in m2.groups()] == [False, False, False]
      and m2.status()["running"] is False, [g["running"] for g in m2.groups()])
m3 = monitor.Monitor(STUB, rec, m.state_path)
m3.set_running(g1["id"], True)
m3.request_stop(remember=False)
m4 = monitor.Monitor(STUB, rec, m.state_path)
m4.resume()
check("控制台退出时停的不算「暂停」，下次接着监控；别的组照旧关着", m4.running() and [g["running"] for g in m4.groups()] == [True, False, False], None)
m4.request_stop()
m4.delete_group(g2["id"])
check("删组连它的高水位一起删", [g["name"] for g in m4.groups()] == ["情报", "空"] and not any(k.startswith(g2["id"]) for k in m4.marks), list(m4.marks))

# 升级：只有「监控谁」的旧状态变成「默认」组，原来的目的地都发，按会话存的高水位挪到组名下
old_dir = tmpdir()
(old_dir / "monitor-state.json").write_text(json.dumps({"watched": ["a@chatroom", "wxid_z"], "running": True}))
(old_dir / "monitor-marks.json").write_text(json.dumps({"a@chatroom": {"ts": 77, "hashes": ["h"]}}))
mold = monitor.Monitor(STUB, rec, old_dir / "monitor-state.json")
groups = mold.groups()
check("旧状态升级成「默认」组，开关和高水位都留着", len(groups) == 1 and groups[0]["name"] == "默认" and groups[0]["chats"] == ["a@chatroom", "wxid_z"]
      and groups[0]["destinations"] == ["d1", "d2"] and groups[0]["running"] and mold.marks == {groups[0]["id"] + "/a@chatroom": {"ts": 77, "hashes": ["h"]}}
      and json.loads((old_dir / "monitor-state.json").read_text())["groups"][0]["name"] == "默认", (groups, mold.marks))
check("升级出来的默认组：刷新间隔跟随全局、提醒关", groups[0]["poll_sec"] is None and groups[0]["notify"] is False, groups[0])
# 改版前存下的组没有 poll_sec、notify：读出来补默认值
old2 = tmpdir()
(old2 / "monitor-state.json").write_text(json.dumps({"groups": [{"id": "g0", "name": "旧组", "chats": ["a@chatroom"], "destinations": ["d1"], "types": [],
      "include": [], "exclude": [], "senders": [], "archive": True, "channels": True, "running": False}]}))
check("旧组读出来补 poll_sec（跟随全局）和 notify（关）", monitor.Monitor(STUB, rec, old2 / "monitor-state.json").groups()[0]["poll_sec"] is None
      and monitor.Monitor(STUB, rec, old2 / "monitor-state.json").groups()[0]["notify"] is False, None)

# ---------- 监控：每组刷新间隔、收件箱、提醒、清理 ----------
import wechat_inbox, wechat_settings

# 设置、收件箱、状态都在临时目录；设置直接写文件（Settings.save 会去建真的存放文件夹）
env = tmpdir()
ARCH, CHAN = env / "微信消息", env / "视频号"
settings_file = env / "settings.json"
def put_settings(**kw):  # 保留期先不限：下面的消息都是 2026-12-01 的，免得哪天跑测试被当成过期的清掉
    settings_file.write_text(json.dumps({"archive_dir": str(ARCH), "channels_dir": str(CHAN), "retention_days": 0, **kw}), encoding="utf-8")
put_settings()
inbox = wechat_inbox.Inbox(env / "inbox.db")
rec2, archives2 = RecordingStore(), {}
mi = monitor.Monitor(STUB, rec2, env / "monitor-state.json", archive_for=lambda g: archives2.setdefault(g["name"], FakeArchive()),
                     inbox=inbox, settings=wechat_settings.Settings(settings_file))
def park(mon):  # 手动调 _tick，不让后台线程插手
    mon.request_stop(remember=False)
    if mon.worker:
        mon.worker.join(5)

# 刷新间隔：组自己的，没设就跟全局
g = mi.save_group({"name": "间隔", "chats": ["a@chatroom"], "destinations": ["d1"]})
check("新组：刷新间隔跟随全局、提醒默认关", g["poll_sec"] is None and g["notify"] is False, g)
check("没查过的组到点", mi.due(g, 1000))
mi.last_run[g["id"]] = 1000
check("全局 30 秒：20 秒时不查、30 秒时查", not mi.due(g, 1020) and mi.due(g, 1030))
put_settings(poll_sec=120)
check("改了全局间隔，跟随的组下一轮就按新的算", not mi.due(g, 1100) and mi.due(g, 1120) and mi.status()["poll_sec"] == 120, mi.status()["poll_sec"])
put_settings()
g = mi.save_group({**g, "poll_sec": 1800}); mi.last_run[g["id"]] = 1000
check("组自己的间隔盖过全局", not mi.due(g, 2000) and mi.due(g, 2800))
g = mi.save_group({**g, "poll_sec": 10})
check("间隔改短，下一轮就按新的算", mi.due(g, 1010))
check("间隔不在可选里报错", _raises(lambda: mi.save_group({**g, "poll_sec": 7}), ValueError, "间隔")
      and _raises(lambda: mi.save_group({**g, "poll_sec": "30"}), ValueError, "间隔")
      and _raises(lambda: mi.save_group({**g, "poll_sec": True}), ValueError, "间隔") and mi.groups()[0]["poll_sec"] == 10, mi.groups())
st = mi.status()
check("status：全局间隔在 poll_sec，每个组带实际间隔", st["poll_sec"] == 30 and [x["poll_sec_effective"] for x in st["groups"]] == [10], st["groups"])
bare = {"id": g["id"], "name": "间隔", "chats": ["a@chatroom"], "destinations": ["d1"]}
check("修改时没带 poll_sec / notify 的保持原值；poll_sec 填 null 回到跟随全局",
      mi.save_group(bare)["poll_sec"] == 10 and mi.save_group({**bare, "notify": True})["notify"] is True and mi.save_group(bare)["notify"] is True
      and mi.save_group({**bare, "notify": False, "poll_sec": None})["poll_sec"] is None
      and mi.status()["groups"][0]["poll_sec_effective"] == 30, mi.groups())
g = mi.groups()[0]

# 线程每次醒来只查到点的组，查完记 last_run；没到点的不碰微信
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": 1000}],
           "history": {"群A": {"username": "a@chatroom", "messages": []}}})
mi.set_running(g["id"], True)
park(mi)
mi._tick(5000)
check("查完记 last_run", mi.last_run[g["id"]] == 5000, mi.last_run)
argv_log = Path(STATE + ".argv")
asked = lambda: len(argv_log.read_text().splitlines()) if argv_log.exists() else 0
n0 = asked()
mi._tick(5010)
check("没到点的组这一轮不碰微信", n0 > 0 and asked() == n0 and mi.last_run[g["id"]] == 5000, (n0, asked()))
mi._tick(5030)
check("到点了才查，查完 last_run 往后挪", asked() > n0 and mi.last_run[g["id"]] == 5030, (n0, asked(), mi.last_run))
mi.set_running(g["id"], False)

# 收件箱、提醒：g2 只要链接（5 条里 1 条带链接）、g3 全收（5 条）、g4 不提醒（2 条）
CHATS = {"a@chatroom": "群A", "b@chatroom": "群B", "c@chatroom": "群C"}
def rec_of(chat, n, who, text, minute, **kw):
    stamp = "2026-12-01 09:%02d" % minute
    return {"schema": wr.SCHEMA, "id": f"{chat}:{n}", "chat": {"id": chat, "name": CHATS[chat], "kind": "group"}, "sender": {"id": "", "name": who},
            "timestamp": monitor.line_time(stamp), "type": "text", "text": text, "links": [], "_line": f"[{stamp}] {who}: {text}", **kw}
def feed(history, broken=()):  # {用户名: 记录列表}，会话的时间戳取最后一条；broken 里的会话在会话列表里、但读历史会报「找不到聊天对象」
    set_state({"sessions": [{"chat": CHATS[u], "username": u, "is_group": True, "timestamp": rs[-1]["timestamp"] if rs else 1000} for u, rs in history.items()],
               "history": {CHATS[u]: {"username": u, "messages": rs} for u, rs in history.items() if u not in broken}})
items = lambda gid: inbox.list(gid, "all", None, 50)["items"]
g2 = mi.save_group({"name": "只要链接", "chats": ["a@chatroom"], "destinations": ["d2"], "types": ["link"], "notify": True})
g3 = mi.save_group({"name": "全收", "chats": ["b@chatroom"], "destinations": ["d1"], "notify": True})
g4 = mi.save_group({"name": "不提醒", "chats": ["c@chatroom"], "destinations": []})
for x in (g2, g3, g4):
    mi.set_running(x["id"], True)
park(mi)
HIST = {"a@chatroom": [], "b@chatroom": [], "c@chatroom": []}
feed(HIST)
tick(mi)  # 对齐高水位
check("第一次只对齐高水位，收件箱里没东西", not inbox.list(None, "all", None, 50)["items"], inbox.list(None, "all", None, 50))
s0 = inbox.events_after(None)["seq"]
HIST["a@chatroom"] = [rec_of("a@chatroom", n, "张三", t, 10 + i) for i, (n, t) in enumerate([(46, "你好"), (47, "在吗"), (48, "开会"), (49, "好的")])] + [
    rec_of("a@chatroom", 50, "张三", "看 https://x.org/p", 14, links=[{"url": "https://x.org/p", "kind": "web", "from": "text"}])]
HIST["b@chatroom"] = [rec_of("b@chatroom", 1, "李四", "长" * 80, 10)] + [rec_of("b@chatroom", n, "李四", "第%d条" % n, 10 + n) for n in range(2, 6)]
HIST["c@chatroom"] = [rec_of("c@chatroom", n, "王五", "第%d条" % n, 10 + n) for n in (1, 2)]
feed(HIST)
tick(mi)
check("收件箱只进过了过滤的", [x["id"] for x in inbox.list(g2["id"], "all", None, 50)["items"]] == ["a@chatroom:50"], items(g2["id"]))
check("收件箱里记录是对外的：带所属组，不带内部字段", items(g2["id"])[0]["groups"] == [g2["id"]] and "_line" not in items(g2["id"])[0]
      and items(g2["id"])[0]["monitor"]["name"] == "只要链接" and items(g2["id"])[0]["group"]["id"] == "a@chatroom:46", items(g2["id"])[0])
check("没开提醒的组照样进收件箱、不记事件", len(items(g4["id"])) == 2 and not [e for e in inbox.events_after(s0)["events"] if e["group_id"] == g4["id"]], items(g4["id"]))
check("全收的组 5 条都进", [x["id"] for x in items(g3["id"])] == ["b@chatroom:%d" % n for n in (5, 4, 3, 2, 1)], [x["id"] for x in items(g3["id"])])
evs = inbox.events_after(s0)["events"]
five_events = [e for e in evs if e["group_id"] == g3["id"]]
check("提醒事件封顶 3 条加汇总", [e["text"].startswith("另有 2 条") for e in five_events] == [False, False, False, True], five_events)
check("提醒正文是「会话 · 发送者：正文前 60 字」，带消息 id；汇总不带", five_events[0]["text"] == "群B · 李四：" + "长" * 60
      and five_events[0]["msg_id"] == "b@chatroom:1" and five_events[1]["text"] == "群B · 李四：第2条" and five_events[3]["text"] == "另有 2 条新消息"
      and five_events[3]["msg_id"] == "" and all(e["kind"] == "message" for e in five_events), five_events)
check("只有过了过滤的才记提醒", [e["text"] for e in evs if e["group_id"] == g2["id"]] == ["群A · 张三：看 https://x.org/p"], evs)
check("没免打扰时事件不标 quiet", evs and not any(e["quiet"] for e in evs), evs)
check("投递结果记进收件箱", [(d["id"], d["ok"]) for d in items(g2["id"])[0]["deliveries"]] == [("d2", True)]
      and all([(d["id"], d["ok"]) for d in x["deliveries"]] == [("d1", True)] for x in items(g3["id"])), items(g3["id"])[0]["deliveries"])
check("没目的地的组不记投递", all(x["deliveries"] == [] for x in items(g4["id"])), items(g4["id"]))
check("JSONL 照存", [i for i, _ in archives2["全收"].added] == ["b@chatroom:%d" % n for n in range(1, 6)], archives2)

# 一轮里有投递失败：记一条 error 事件；下轮重试成功后投递结果改成成功
s0 = inbox.events_after(None)["seq"]
rec2.fail = True
HIST["b@chatroom"].append(rec_of("b@chatroom", 6, "李四", "会失败的", 20))
feed(HIST)
tick(mi)
evs = inbox.events_after(s0)["events"]
check("投递失败：一轮只记一条 error 事件", [e["kind"] for e in evs] == ["message", "error"] and evs[1]["group_id"] == g3["id"]
      and "全收" in evs[1]["text"] and "目的地d1" in evs[1]["text"], evs)
check("失败的投递也记进收件箱", [(d["id"], d["ok"]) for d in items(g3["id"])[0]["deliveries"]] == [("d1", False)], items(g3["id"])[0]["deliveries"])
rec2.fail = False
tick(mi)
check("重试成功后投递结果改成成功，已经提醒过的不再记事件", [(d["id"], d["ok"]) for d in items(g3["id"])[0]["deliveries"]] == [("d1", True)]
      and len(inbox.events_after(s0)["events"]) == 2, (items(g3["id"])[0]["deliveries"], inbox.events_after(s0)["events"]))

# 免打扰时段：照样抓、存、转发，事件标 quiet；时段外不标
put_settings(quiet={"on": True, "from": "23:00", "to": "08:00"})
s0 = inbox.events_after(None)["seq"]
HIST["b@chatroom"].append(rec_of("b@chatroom", 7, "李四", "夜里的", 30))
feed(HIST)
tick(mi, datetime(2026, 12, 13, 23, 30).timestamp())
quiet_events = inbox.events_after(s0)["events"]
check("免打扰时事件标 quiet，转发照常", [e["text"] for e in quiet_events] == ["群B · 李四：夜里的"] and all(e["quiet"] for e in quiet_events)
      and rec2.calls[-1][1] == ["夜里的"], (quiet_events, rec2.calls[-1]))
s0 = inbox.events_after(None)["seq"]
HIST["b@chatroom"].append(rec_of("b@chatroom", 8, "李四", "白天的", 31))
feed(HIST)
tick(mi, datetime(2026, 12, 13, 12, 0).timestamp())
check("免打扰时段外的事件不标 quiet", [e["quiet"] for e in inbox.events_after(s0)["events"]] == [False], inbox.events_after(s0)["events"])
put_settings()

# 收件箱写不进去（路径换成一个目录）：转发、存 JSON 照常，活动里记一条错
good_path = inbox.path
inbox.path = env
HIST["b@chatroom"].append(rec_of("b@chatroom", 9, "李四", "收件箱坏了也要发", 40))
feed(HIST)
tick(mi)
check("收件箱写不进去，转发照常", rec2.calls[-1][1] == ["收件箱坏了也要发"] and any(a["kind"] == "error" for a in mi.activity), (rec2.calls[-1], mi.activity[-3:]))
check("收件箱写不进去，JSON 照存，活动里说明是收件箱", ("b@chatroom:9", "全收") in archives2["全收"].added
      and any(a["kind"] == "error" and "收件箱" in a["detail"] for a in mi.activity), mi.activity[-3:])
inbox.path = good_path
HIST["b@chatroom"].append(rec_of("b@chatroom", 10, "李四", "好了", 41))
feed(HIST)
tick(mi)
check("收件箱好了之后接着收", [x["id"] for x in items(g3["id"])][0] == "b@chatroom:10" and "b@chatroom:9" not in [x["id"] for x in items(g3["id"])], [x["id"] for x in items(g3["id"])][:3])

# 线程里出的错：记 error 事件，同样的字 10 分钟内只记一次
T0 = time.time()
real_sessions, errs0 = pipeline.list_sessions, inbox.events_after(None)["seq"]
def boom(cli, limit=50):
    raise pipeline.PipelineError("wechat-cli 响应超时")
pipeline.list_sessions = boom
try:
    mi.last_cleanup = T0
    for dt in (0, 60, 601):
        mi.last_run.clear()
        mi._step(T0 + dt)
finally:
    pipeline.list_sessions = real_sessions
errs = [e for e in inbox.events_after(errs0)["events"]]
check("线程里的错记 error 事件，同样的字 10 分钟内只记一次", [(e["kind"], e["text"]) for e in errs] == [("error", "wechat-cli 响应超时")] * 2
      and sum(1 for a in mi.activity if a["detail"] == "wechat-cli 响应超时") == 3, (errs, mi.activity[-4:]))
def odd(now=None):
    raise RuntimeError("意外")
mi._tick = odd
try:
    mi._step(T0 + 700)
finally:
    del mi._tick
check("意外的错也记事件，线程不死", [e["text"] for e in inbox.events_after(errs0)["events"]][-1] == "内部错误：RuntimeError", inbox.events_after(errs0)["events"])

# 清理按天：线程第一次醒来清一次，之后每 24 小时一次；线程起来就清一次
cleaned = []
mi.cleanup = lambda now: cleaned.append(now)
mi.last_cleanup = 0.0
for dt in (0, 3600, 86400 + 1):
    mi._step(T0 + dt)
check("清理：醒来第一次做一次，之后每 24 小时一次", cleaned == [T0, T0 + 86401], cleaned)
cleaned.clear()
monitor.TICK_SEC = 0.05
mi.last_cleanup = time.time()  # 刚清过，线程重新起来还是要清一次
gt = mi.save_group({"name": "线程", "chats": ["z@chatroom"]})
mi.set_running(gt["id"], True)  # 起线程
for _ in range(100):
    if cleaned:
        break
    time.sleep(0.05)
park(mi)
monitor.TICK_SEC = 5
check("真线程：起来后醒来就清理一次，不是每次醒来都清", len(cleaned) == 1, cleaned)
del mi.cleanup
mi.set_running(gt["id"], False)

# 删组：收件箱一起忘掉这个组（只属于这个组的消息跟着没了）
mi.delete_group(g2["id"])
check("删组：收件箱里这个组的消息也没了", items(g2["id"]) == [] and "a@chatroom:50" not in [x["id"] for x in inbox.list(None, "all", None, 50)["items"]], items(g2["id"]))
class SpyInbox:
    def __init__(self): self.forgot, self.fail = [], False
    def forget_group(self, gid):
        if self.fail:
            raise sqlite3.OperationalError("database is locked")
        self.forgot.append(gid)
spy = SpyInbox()
mf = monitor.Monitor(STUB, rec2, env / "spy-state.json", inbox=spy)
gf = mf.save_group({"name": "要删的", "chats": ["a@chatroom"]})
mf.delete_group(gf["id"])
check("删组时收件箱一起忘掉这个组", spy.forgot == [gf["id"]] and mf.groups() == [], spy.forgot)
spy.fail = True
gf = mf.save_group({"name": "要删的", "chats": ["a@chatroom"]})
mf.delete_group(gf["id"])
check("收件箱忘不掉，组照样删掉、活动里记一条", mf.groups() == [] and any(a["kind"] == "error" and "收件箱" in a["detail"] for a in mf.activity), mf.activity)

# 清理：收件箱按保留期删（收藏的留着）；组文件夹里只删过期的 <日期>.jsonl 和 <日期>/
root = tmpdir(); gd = root / "情报"; (gd / "2026-10-01").mkdir(parents=True); (gd / "2026-10-01.jsonl").write_text("x"); (gd / ".wechat-monitor").write_text("")
(gd / "2026-12-12.jsonl").write_text("x"); (gd / "笔记.txt").write_text("x"); (root / "2026-10-01.jsonl").write_text("x")
(gd / "2026-10-01" / "图.jpg").write_text("x"); (gd / "2026-12-12").mkdir(); (gd / "2026-12-12" / "图.jpg").write_text("x")
for odd_name in ("2026-10-01.json", "2026-10-01.jsonl.bak", "2026-13-45.jsonl", "x2026-10-01.jsonl", "2026-10-1.jsonl", "2026-10-03"):
    (gd / odd_name).write_text("x")  # 名字不对：不碰（2026-10-03 是文件，不是文件夹）
(gd / "2026-10-06.jsonl").mkdir()  # 名字像文件、其实是文件夹：不碰
(gd / "2026-10-07x").mkdir()
outside = tmpdir(); (outside / "2026-10-01.jsonl").write_text("别人的"); (outside / "keep.txt").write_text("别人的")
(gd / "2026-10-04.jsonl").symlink_to(outside / "keep.txt"); (gd / "2026-10-05").symlink_to(outside)  # 符号链接：不跟、不删
(root / "已删的组").mkdir(); (root / "已删的组" / "2026-10-01.jsonl").write_text("x")  # 不是现有监控组的文件夹：不碰
csettings = env / "cleanup-settings.json"
csettings.write_text(json.dumps({"archive_dir": str(root), "channels_dir": str(CHAN)}))  # 保留期没写：默认 30 天
cin = wechat_inbox.Inbox(env / "cleanup-inbox.db")
day = lambda s: monitor.line_time(s + " 12:00")
cin.add("x", [{"id": "o@chatroom:1", "timestamp": day("2026-10-01")}, {"id": "o@chatroom:2", "timestamp": day("2026-10-02")},
              {"id": "o@chatroom:3", "timestamp": day("2026-12-12")}])
cin.star("o@chatroom:2", True)
mc = monitor.Monitor(STUB, rec2, env / "cleanup-state.json", inbox=cin, settings=wechat_settings.Settings(csettings))
mc.save_group({"name": "情报", "chats": ["a@chatroom"]})
mc.cleanup(datetime(2026, 12, 13).timestamp())  # 保留 30 天
check("清理：过期的日期文件和文件夹删掉", not (gd / "2026-10-01.jsonl").exists() and not (gd / "2026-10-01").exists() and (gd / "2026-12-12.jsonl").exists(), sorted(p.name for p in gd.iterdir()))
check("清理：没过期的文件夹连里面的媒体留着", (gd / "2026-12-12" / "图.jpg").exists(), None)
check("清理：组文件夹外的日期文件不碰", (gd / "笔记.txt").exists() and (root / "2026-10-01.jsonl").exists(), None)
check("清理：名字不对的、类型不对的、符号链接都不碰", all((gd / n).exists() or (gd / n).is_symlink() for n in
      ("2026-10-01.json", "2026-10-01.jsonl.bak", "2026-13-45.jsonl", "x2026-10-01.jsonl", "2026-10-1.jsonl", "2026-10-03", "2026-10-06.jsonl", "2026-10-07x",
       "2026-10-04.jsonl", "2026-10-05")) and (outside / "2026-10-01.jsonl").read_text() == "别人的" and (outside / "keep.txt").exists(), sorted(p.name for p in gd.iterdir()))
check("清理：不是现有监控组的文件夹不碰", (root / "已删的组" / "2026-10-01.jsonl").exists(), None)
check("清理：收件箱按保留期删，收藏的留着", [x["id"] for x in cin.list(None, "all", None, 50)["items"]] == ["o@chatroom:3", "o@chatroom:2"],
      [x["id"] for x in cin.list(None, "all", None, 50)["items"]])
csettings.write_text(json.dumps({"archive_dir": str(root), "channels_dir": str(CHAN), "retention_days": 0}))
(gd / "2026-11-01.jsonl").write_text("x")
mc.cleanup(datetime(2027, 12, 13).timestamp())
check("保留 0 天（一直留）：什么都不删", (gd / "2026-11-01.jsonl").exists() and (gd / "2026-12-12.jsonl").exists() and len(cin.list(None, "all", None, 50)["items"]) == 2, None)
csettings.write_text(json.dumps({"archive_dir": str(root), "channels_dir": str(CHAN), "retention_days": 7}))
(root / "无权").mkdir(); (root / "无权" / "2026-10-01.jsonl").write_text("x"); (root / "无权" / ".wechat-monitor").write_text("")
mc.save_group({"name": "无权", "chats": ["a@chatroom"]})
os.chmod(root / "无权", 0)  # 读不了的文件夹：这次跳过、不抛、活动里记一条，下次再试
try:
    mc.cleanup(datetime(2026, 12, 13).timestamp())
    skipped = True
except Exception as e:
    skipped = repr(e)
os.chmod(root / "无权", 0o755)
check("清理出了 OSError：跳过这次，不抛，活动里记一条", skipped is True and any(a["kind"] == "error" and "清理" in a["detail"] for a in mc.activity), (skipped, mc.activity))
mc.cleanup(datetime(2026, 12, 13).timestamp())
check("下次再试就清掉了", not (root / "无权" / "2026-10-01.jsonl").exists() and (gd / "2026-12-12.jsonl").exists(), None)
mn = monitor.Monitor(STUB, rec2, env / "nosettings-state.json", inbox=cin)
mn.save_group({"name": "情报", "chats": ["a@chatroom"]})
mn.cleanup(datetime(2030, 1, 1).timestamp())
check("没接设置：什么都不清", len(cin.list(None, "all", None, 50)["items"]) == 2, None)

# 同一会话在几个组里：每个组各按「对这个组是不是新的」提醒，先处理的组没开提醒也不影响后面的
CHATS.update({"d@chatroom": "群D", "e@chatroom": "群E", "f@chatroom": "群F", "x@chatroom": "群X", "y@chatroom": "群Y", "z@chatroom": "群Z"})
class FlakyArchive:  # 第一次存失败（磁盘满），之后好了
    def __init__(self): self.added, self.calls = [], 0
    def add(self, records):
        self.calls += 1
        if self.calls == 1:
            raise OSError(28, "磁盘满")
        self.added += [(r["id"], r["monitor"]["name"]) for r in records]
class BoomArchive:  # 意外的错（不是 OSError）
    def add(self, records): raise RuntimeError("意外")
archives3 = {}
archive3_for = lambda g: archives3.setdefault(g["name"], {"存不下": FlakyArchive, "炸了": BoomArchive}.get(g["name"], FakeArchive)())
rec3 = RecordingStore()
mx = monitor.Monitor(STUB, rec3, env / "iso-state.json", archive_for=archive3_for, inbox=inbox, settings=wechat_settings.Settings(settings_file))
ga = mx.save_group({"name": "先到的不提醒", "chats": ["d@chatroom"]})
gb = mx.save_group({"name": "后到的提醒", "chats": ["d@chatroom"], "notify": True})
gc = mx.save_group({"name": "也提醒", "chats": ["d@chatroom"], "notify": True})
for x in (ga, gb, gc):
    mx.set_running(x["id"], True)
park(mx)
H3 = {"d@chatroom": []}
feed(H3)
tick(mx)  # 对齐
s0 = inbox.events_after(None)["seq"]
H3["d@chatroom"] = [rec_of("d@chatroom", 1, "赵六", "同一条", 10)]
feed(H3)
tick(mx)
evs = inbox.events_after(s0)["events"]
check("同一会话在两个组：先处理的组没开提醒，后面开了提醒的组照样提醒", [e["text"] for e in evs if e["group_id"] == gb["id"]] == ["群D · 赵六：同一条"]
      and not [e for e in evs if e["group_id"] == ga["id"]], evs)
check("两个组都开了提醒：各提醒一次（同一条两次）", [e["group_id"] for e in evs] == [gb["id"], gc["id"]], evs)
check("收件箱里还是同一条消息，带三个组", [(x["id"], x["groups"]) for x in items(ga["id"])] == [("d@chatroom:1", [ga["id"], gb["id"], gc["id"]])], items(ga["id"]))

# 存 JSON 失败 + 投递失败，下一轮重试成功：消息只提醒一次（重试时对这个组已经不是新的了）
gd = mx.save_group({"name": "存不下", "chats": ["e@chatroom"], "destinations": ["d1"], "notify": True})
mx.set_running(gd["id"], True); park(mx)
H3["e@chatroom"] = []
feed(H3); tick(mx)
s0 = inbox.events_after(None)["seq"]
H3["e@chatroom"] = [rec_of("e@chatroom", 1, "钱七", "存不下也要提醒", 11)]
rec3.fail = True
feed(H3); tick(mx)
rec3.fail = False
tick(mx)
evs = [e for e in inbox.events_after(s0)["events"] if e["group_id"] == gd["id"]]
check("存 JSON 失败、投递失败后重试：只提醒一次，存 JSON 重试成功", [(e["kind"], e["text"]) for e in evs if e["kind"] == "message"] == [("message", "群E · 钱七：存不下也要提醒")]
      and archives3["存不下"].added == [("e@chatroom:1", "存不下")] and any(a["kind"] == "error" and "存 JSON 失败" in a["detail"] for a in mx.activity), (evs, mx.activity[-4:]))
check("重试成功后投递结果是成功", [(d["id"], d["ok"]) for d in items(gd["id"])[0]["deliveries"]] == [("d1", True)], items(gd["id"])[0]["deliveries"])

# 目的地一直挂着：同一组、同样的目的地，10 分钟内只记一次 error 事件；换了一组目的地、或隔够 10 分钟就再记
gf = mx.save_group({"name": "目的地挂了", "chats": ["f@chatroom"], "destinations": ["d1", "d2"]})
gg = mx.save_group({"name": "另一个挂了", "chats": ["f@chatroom"], "destinations": ["d1", "d2"]})
for x in (gf, gg):
    mx.set_running(x["id"], True)
park(mx)
B = time.time()
H3["f@chatroom"] = []
feed(H3); tick(mx, B - 1000)
s0 = inbox.events_after(None)["seq"]
H3["f@chatroom"] = [rec_of("f@chatroom", 1, "孙八", "发不出去", 12)]
rec3.fail = True
feed(H3)
errors_of = lambda gid: [e for e in inbox.events_after(s0)["events"] if e["kind"] == "error" and e["group_id"] == gid]
for dt in (0, 30, 60):
    tick(mx, B + dt)
check("一直失败：10 分钟内每组只记一条 error 事件（每轮都重试，投递结果照样更新）", len(errors_of(gf["id"])) == 1 and len(errors_of(gg["id"])) == 1
      and sum(1 for c in rec3.calls if c[1] == ["发不出去"]) >= 6, (inbox.events_after(s0)["events"], len(rec3.calls)))
tick(mx, B + 601)
check("隔够 10 分钟再记一条", len(errors_of(gf["id"])) == 2 and len(errors_of(gg["id"])) == 2, inbox.events_after(s0)["events"])
mx.save_group({**gf, "destinations": ["d1"]})
tick(mx, B + 631)
check("失败的目的地换了，不算同一个错，立刻记", len(errors_of(gf["id"])) == 3 and len(errors_of(gg["id"])) == 2, [(e["group_id"], e["text"]) for e in inbox.events_after(s0)["events"] if e["kind"] == "error"])
rec3.fail = False
tick(mx, B + 700)

# 一个组出错（读历史报错、或存 JSON 抛意外的错）不拖累同一轮后面的组；出错的组按自己的间隔再试，不是每 5 秒
gx = mx.save_group({"name": "会出错的", "chats": ["x@chatroom"], "destinations": ["d1"]})
gz = mx.save_group({"name": "炸了", "chats": ["z@chatroom"], "destinations": ["d1"]})
gy = mx.save_group({"name": "照样发的", "chats": ["y@chatroom"], "destinations": ["d2"], "notify": True})
for x in (gx, gz, gy):
    mx.set_running(x["id"], True)
park(mx)
H3["x@chatroom"], H3["y@chatroom"], H3["z@chatroom"] = [], [], []
feed(H3); tick(mx, B + 1000)
H3["x@chatroom"] = [rec_of("x@chatroom", 1, "李一", "读不到", 20)]
H3["z@chatroom"] = [rec_of("z@chatroom", 1, "李二", "存时炸", 21)]
H3["y@chatroom"] = [rec_of("y@chatroom", 1, "周九", "照常", 22)]
feed(H3, broken=("x@chatroom",))
s0 = inbox.events_after(None)["seq"]
asked_x = lambda: sum(1 for l in argv_log.read_text().splitlines() if json.loads(l)[:2] == ["history", "群X"])
mx.last_run.clear()
mx._tick(B + 1100)
check("一个组读历史出错：同一轮后面的组照样发、照样提醒", rec3.calls[-1] == (("d2",), ["照常"])
      and [e["text"] for e in inbox.events_after(s0)["events"] if e["group_id"] == gy["id"]] == ["群Y · 周九：照常"], (rec3.calls[-2:], inbox.events_after(s0)["events"]))
errs = [(e["group_id"], e["text"]) for e in inbox.events_after(s0)["events"] if e["kind"] == "error"]
check("出错的组记 error 事件（带组名），活动里也记", len(errs) == 2 and errs[0][0] == gx["id"] and errs[0][1].startswith("会出错的 · ") and "群X" in errs[0][1]
      and errs[1] == (gz["id"], "炸了 · 内部错误：RuntimeError") and any(a["kind"] == "error" and a["group_name"] == "会出错的" for a in mx.activity), (errs, mx.activity[-4:]))
check("一个组抛意外的错也不拖累别的组，出错的组都记了 last_run", all(mx.last_run[x["id"]] == B + 1100 for x in (gx, gz, gy)), mx.last_run)
n = asked_x()
mx._tick(B + 1105)
check("出错的组按自己的间隔再试，不是每 5 秒", asked_x() == n, (n, asked_x()))
mx._tick(B + 1130)
check("到点了再试；同样的错 10 分钟内不再记事件", asked_x() == n + 1 and len([e for e in inbox.events_after(s0)["events"] if e["kind"] == "error"]) == 2, asked_x())

# 清理抛了意外的错不影响这一轮的查询
def bad_cleanup(now):
    raise RuntimeError("清理炸了")
mx.cleanup, mx.last_cleanup = bad_cleanup, 0.0
mx.last_run.clear()
mx._step(B + 2000)
check("清理抛意外的错：这一轮照样查，错记成事件", all(mx.last_run[x["id"]] == B + 2000 for x in (gx, gz, gy))
      and [e["text"] for e in inbox.events_after(s0)["events"]].count("内部错误：RuntimeError") == 1, (mx.last_run, inbox.events_after(s0)["events"]))
del mx.cleanup

# 按天的 JSONL：一行一条，媒体复制到当天的文件夹；取不到的写原因
saved_mc = wr.media_content
wr.media_content = lambda ref, cli: (pic, ".jpg") if ref["k"] == "img" else (_ for _ in ()).throw(wm.MediaError("本机没有"))
base_rec = {"schema": wr.SCHEMA, "chat": {"id": "g@chatroom", "name": "群/A", "kind": "group"}, "timestamp": ts, "_line": "x"}
root = tmpdir()
wr.Archive(root, lambda: STUB).add([
    {**base_rec, "id": "g@chatroom:7", "type": "image", "media": {"kind": "image", "available": True, "_ref": {"k": "img", "p": "a"}}},
    {**base_rec, "id": "g@chatroom:8", "type": "video", "media": {"kind": "video", "available": True, "_ref": {"k": "video", "p": "b"}}},
    {**base_rec, "id": "g@chatroom:9", "type": "image", "media": {"kind": "image", "available": False, "_ref": {"k": "img", "p": ""}}},
    {**base_rec, "id": "g@chatroom:10", "type": "text", "text": "hi"}])
day = time.strftime("%Y-%m-%d", time.localtime(ts))
rows = [json.loads(x) for x in (root / f"{day}.jsonl").read_text(encoding="utf-8").splitlines()]
check("JSONL：一行一条，内部字段去掉，图片复制到当天文件夹", len(rows) == 4 and not any("_line" in r for r in rows)
      and rows[0]["media"] == {"kind": "image", "available": True, "file": f"{day}/群_A_7.jpg", "size": len(pic)}
      and (root / day / "群_A_7.jpg").read_bytes() == pic, rows[0])
check("JSONL：取不到的写原因，微信没下载的只记信息", rows[1]["media"]["error"] == "本机没有" and "file" not in rows[1]["media"]
      and rows[2]["media"] == {"kind": "image", "available": False} and rows[3]["text"] == "hi", rows[1:])
# 分组：同一会话同一个人连着发、相邻不超过 2 分钟的算一组；别人插话、隔太久、系统消息都另起一组；跨批次接着分
G = lambda i, who, t, chat="g@chatroom": {"id": f"{chat}:{i}", "chat": {"id": chat}, "sender": {"id": who, "name": who}, "timestamp": t}
batch1 = [G(1, "a", 1000), G(2, "a", 1030), G(3, "a", 1100), G(4, "b", 1110), G(5, "a", 1120), G(6, "a", 1500), G(7, "", 1510), G(8, "", 1511)]
last = wr.assign_groups(batch1)
batch2 = [G(9, "", 1512), G(10, "c", 1520), G(11, "c", 1600)]
wr.assign_groups(batch2, last)
batch3 = [G(12, "c", 1650), G(13, "c", 1660, chat="other@chatroom")]
wr.assign_groups(batch3, {"chat": "g@chatroom", "sender": "c", "ts": 1600, "id": "g@chatroom:10", "index": 1})
got = [(r["id"].split(":")[1], r["group"]["id"].split(":")[1], r["group"]["index"]) for r in batch1 + batch2 + batch3]
check("分组：连着发的一组、别人插话或隔太久另起、系统消息各自一组、跨批次接着分、换会话另起", got == [
    ("1", "1", 0), ("2", "1", 1), ("3", "1", 2), ("4", "4", 0), ("5", "5", 0), ("6", "6", 0), ("7", "7", 0), ("8", "8", 0),
    ("9", "9", 0), ("10", "10", 0), ("11", "10", 1), ("12", "10", 2), ("13", "13", 0)], got)
wr.media_content = lambda ref, cli: (time.sleep(0.3), (pic, ".jpg"))[1]
t0 = time.time()
outs = [o for _, o in wr.copy_all([{**base_rec, "id": f"g@chatroom:{i}", "type": "image",
                                    "media": {"kind": "image", "available": True, "_ref": {"k": "img", "p": "a"}}} for i in range(8)],
                                  STUB, lambda r, name, data: name)]
spent = time.time() - t0
check("媒体并发去取（8 条各 0.3 秒，一共不到 1 秒），按原顺序写", spent < 1.0
      and [o["media"]["file"] for o in outs] == [f"群_A_{i}.jpg" for i in range(8)], (spent, [o["media"].get("file") for o in outs]))
wr.media_content = saved_mc

# ---------- HTTP handler (socketpair) ----------
cfg = tmpdir() / "config.json"
ARCHIVE_T, CHANNELS_T = tmpdir() / "微信消息", tmpdir() / "视频号"  # 设置里的存放位置指到临时目录，不碰真的「下载」
cfg.with_name("settings.json").write_text(json.dumps({"archive_dir": str(ARCHIVE_T), "channels_dir": str(CHANNELS_T)}))
server, app = web.make_server(cfg, 0)
Handler = server.RequestHandlerClass
PORT = server.server_port

def http(method, path, body=None, csrf=None, origin=True, host=True):
    a, b = socket.socketpair()
    t = threading.Thread(target=Handler, args=(b, ("test", 0), server)); t.start()
    data = json.dumps(body).encode() if body is not None else b""
    head = "%s %s HTTP/1.1\r\n" % (method, path)
    head += "Host: %s\r\n" % ("127.0.0.1:%d" % PORT if host else "evil.example")
    head += "Content-Length: %d\r\n" % len(data)
    head += "Content-Type: application/json\r\n"
    if origin:
        head += "Origin: http://127.0.0.1:%d\r\n" % PORT
    if csrf:
        head += "X-Console-Token: %s\r\n" % csrf
    a.sendall(head.encode() + b"\r\n" + data)
    t.join(); b.close()
    raw = b""
    while chunk := a.recv(65536):
        raw += chunk
    a.close()
    status = int(raw.split(b" ", 2)[1])
    return status, json.loads(raw.split(b"\r\n\r\n", 1)[1])

# 用真实 pipeline 读 stub（ready 态）
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "unread": 1,
                         "last_message": "hi", "time": "09:03", "timestamp": 1000},
                        {"chat": "张三", "username": "wxid_z", "is_group": False, "timestamp": 500}],
           "history": {"群A": {"messages": ["[2026-12-01 09:03] 张三: 预览消息 https://mp.weixin.qq.com/s/kk"]}}})
s, d = http("GET", "/api/state")
TOKEN = d["csrf"]
check("state 返回 setup+monitor+csrf", s == 200 and "setup" in d and "monitor" in d and TOKEN, d)
s, d = http("GET", "/api/state", host=False)
check("错误 Host 403", s == 403, (s, d))
s, d = http("GET", "/api/sessions")
check("sessions 列出并标记 watched", s == 200 and len(d["sessions"]) == 2 and d["sessions"][0]["watched"] is False, d)
argv_log = Path(STATE + ".argv")
check("会话列表取全部（不止最近 50 个）", '"--limit", "%d"' % web.SESSION_LIST_MAX in argv_log.read_text().splitlines()[-1], argv_log.read_text())
set_state({"sessions": [{"chat": "filehelper", "username": "filehelper", "is_group": False, "timestamp": 1}]})
s, d = http("GET", "/api/sessions")
check("通讯录里没名字的文件传输助手显示中文名", d["sessions"][0]["chat"] == "文件传输助手", d)
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "unread": 1,
                         "last_message": "hi", "time": "09:03", "timestamp": 1000},
                        {"chat": "张三", "username": "wxid_z", "is_group": False, "timestamp": 500}],
           "history": {"群A": {"messages": ["[2026-12-01 09:03] 张三: 预览消息 https://mp.weixin.qq.com/s/kk"]}}})
s, d = http("POST", "/api/group-save", {"name": "情报", "chats": ["a@chatroom"], "types": ["link"], "include": "芯片"}, csrf=TOKEN)
GID = d.get("group", {}).get("id")
check("group-save 新建监控组，返回组和最新状态", s == 200 and GID and d["group"]["include"] == ["芯片"]
      and [g["name"] for g in d["monitor"]["groups"]] == ["情报"], (s, d))
s, d = http("POST", "/api/group-save", {"name": "x"})
check("POST 无 CSRF 403", s == 403, (s, d))
s, d = http("POST", "/api/group-save", {"name": "x"}, csrf=TOKEN, origin=False)
check("POST 错 Origin 403", s == 403, (s, d))
s, d = http("POST", "/api/group-save", {"name": "情报"}, csrf=TOKEN)
check("group-save 重名 400", s == 400 and "同名" in d["error"], (s, d))
s, d = http("POST", "/api/group-save", {"name": "坏的", "types": ["nope"]}, csrf=TOKEN)
check("group-save 类型不对 400", s == 400, (s, d))
s, d = http("GET", "/api/sessions")
check("在组里的会话标记 watched", [x for x in d["sessions"] if x["username"] == "a@chatroom"][0]["watched"], d)
s, d = http("POST", "/api/group-run", {"id": GID, "running": True}, csrf=TOKEN)
check("group-run 开", s == 200 and d["groups"][0]["running"] and d["running"], d)
s, d = http("POST", "/api/group-run", {"id": GID, "running": False}, csrf=TOKEN)
check("group-run 关", s == 200 and not d["groups"][0]["running"], d)
s, d = http("POST", "/api/group-run", {"id": "nope", "running": True}, csrf=TOKEN)
check("group-run 不存在的组 400", s == 400, (s, d))
s, d = http("GET", "/api/state")
check("state 带存 JSONL 的文件夹（取自设置）", d.get("archive_dir") == str(ARCHIVE_T), d.get("archive_dir"))
check("state 带 settings（缺的项补默认值）", d.get("settings", {}).get("poll_sec") == 30 and d["settings"]["archive_dir"] == str(ARCHIVE_T)
      and d["settings"]["quiet"] == {"on": False, "from": "23:00", "to": "08:00"}, d.get("settings"))
s, d2 = http("GET", "/api/settings")
check("GET /api/settings 和 state 里的一致", s == 200 and d2 == d["settings"], (s, d2))
check("监控组的存放文件夹在设置的位置下", app.monitor.archive_for({"name": "情报", "id": "x"}).root == ARCHIVE_T / "情报", None)
NEW_ARCHIVE, NEW_CHANNELS = tmpdir() / "新消息", tmpdir() / "新视频号"
s, d2 = http("POST", "/api/settings-save", {**d["settings"], "poll_sec": 60, "archive_dir": str(NEW_ARCHIVE), "channels_dir": str(NEW_CHANNELS),
                                            "quiet": {"on": True, "from": "22:00", "to": "07:00"}}, csrf=TOKEN)
check("settings-save 保存成功并返回保存后的设置", s == 200 and d2["poll_sec"] == 60 and d2["quiet"]["on"] and d2["archive_dir"] == str(NEW_ARCHIVE), (s, d2))
check("settings-save 文件权限 600、位置建好", oct(cfg.with_name("settings.json").stat().st_mode & 0o777) == "0o600"
      and NEW_ARCHIVE.is_dir() and NEW_CHANNELS.is_dir(), None)
s, d3 = http("GET", "/api/state")
check("保存后 state、监控组文件夹、视频号下载位置都跟着换", d3["settings"] == d2 and d3["archive_dir"] == str(NEW_ARCHIVE)
      and app.monitor.archive_for({"name": "情报", "id": "x"}).root == NEW_ARCHIVE / "情报" and app.channels.out_dir == NEW_CHANNELS,
      (d3.get("archive_dir"), app.channels.out_dir))
s, d3 = http("POST", "/api/settings-save", {**d2, "poll_sec": 7}, csrf=TOKEN)
check("settings-save 不合法 400，点名刷新间隔", s == 400 and "刷新间隔" in d3["error"], (s, d3))
s, d3 = http("GET", "/api/settings")
check("不合法的保存没改动设置", d3 == d2, d3)
s, d3 = http("POST", "/api/settings-save", {**d2, "poll_sec": 30})
check("settings-save 无 CSRF 403", s == 403, (s, d3))
# 保留期换了：清理时间归零，监控线程下一次醒来就按新的清，不等到一天以后；别的设置换了不动它
app.monitor.last_cleanup = 12345.0
s, d3 = http("POST", "/api/settings-save", {**d2, "poll_sec": 120}, csrf=TOKEN)
check("settings-save 没改保留期：清理时间不动", s == 200 and app.monitor.last_cleanup == 12345.0, (s, app.monitor.last_cleanup))
s, d3 = http("POST", "/api/settings-save", {**d2, "poll_sec": 120, "retention_days": 7}, csrf=TOKEN)
check("settings-save 改了保留期：清理时间归零（下一次醒来就清）", s == 200 and d3["retention_days"] == 7 and app.monitor.last_cleanup == 0, (s, d3, app.monitor.last_cleanup))
app.monitor.last_cleanup = 12345.0
s, d3 = http("POST", "/api/settings-save", {**d2, "poll_sec": 120, "retention_days": 7, "badge": False}, csrf=TOKEN)
check("settings-save 保留期保存前后一样：清理时间不动", s == 200 and app.monitor.last_cleanup == 12345.0, (s, app.monitor.last_cleanup))
s, d3 = http("POST", "/api/settings-save", {**d2, "retention_days": 90, "poll_sec": 7}, csrf=TOKEN)
check("settings-save 不合法的保存不动清理时间", s == 400 and app.monitor.last_cleanup == 12345.0, (s, app.monitor.last_cleanup))
http("POST", "/api/settings-save", d2, csrf=TOKEN)  # 设置还原，后面的测试接着用
# archive-reveal 只在访达里「显示」文件夹（open -R）：存放位置可以设成 .app，open <文件夹> 会把它启动起来
opened = []
real_run = web.subprocess.run
def fake_run_open(args, **kw):
    if args and args[0] == "open":
        opened.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")
    return real_run(args, **kw)
web.subprocess.run = fake_run_open
new_gid = app.monitor.save_group({"name": "按钮新建", "chats": ["a@chatroom"]})["id"]
user_gid = app.monitor.save_group({"name": "用户的", "chats": ["a@chatroom"]})["id"]
(NEW_ARCHIVE / "用户的" / "2025-08-01").mkdir(parents=True)  # 用户自己的同名文件夹
try:
    s, d3 = http("POST", "/api/archive-reveal", {}, csrf=TOKEN)
    s4, d4 = http("POST", "/api/archive-reveal", {"id": GID}, csrf=TOKEN)
    s5, _ = http("POST", "/api/archive-reveal", {"id": new_gid}, csrf=TOKEN)
    s6, _ = http("POST", "/api/archive-reveal", {"id": user_gid}, csrf=TOKEN)
finally:
    web.subprocess.run = real_run
    opened_more = opened[2:]
    del opened[2:]  # 下面原有的检查只看前两次
    app.monitor.delete_group(new_gid); app.monitor.delete_group(user_gid)
check("archive-reveal：组文件夹不在就建、带上清理认的标记；用户自己的同名文件夹不认领", s5 == 200 and s6 == 200 and len(opened_more) == 2
      and (NEW_ARCHIVE / "按钮新建" / ".wechat-monitor").is_file() and not (NEW_ARCHIVE / "用户的" / ".wechat-monitor").exists(),
      (s5, s6, sorted(p.name for p in NEW_ARCHIVE.iterdir())))
check("archive-reveal 用 open -R 在访达里显示（总的和某个组的），不带别的参数", s == 200 and s4 == 200 and len(opened) == 2
      and all(a[:2] == ["open", "-R"] and len(a) == 3 for a in opened) and opened[0][2] == d3["path"] == str(NEW_ARCHIVE)
      and opened[1][2] == d4["path"] == str(NEW_ARCHIVE / "情报"), (opened, d3, d4))
# 没人接住的意外：回 500 和通用的中文提示（不带异常文字、请求内容），活动里只记异常类名；不能让连接直接断
def http_try(*a, **kw):  # 连接被直接断掉（没有回应）时 http() 会抛，这里记成 (None, 错)
    try:
        return http(*a, **kw)
    except Exception as e:
        return None, repr(e)
real_public, real_delete = app.destinations.public, app.destinations.delete
def oops(*a, **kw):
    raise RuntimeError("SECRET-chat-content")
app.destinations.public = app.destinations.delete = oops
try:
    s_get, d_get = http_try("GET", "/api/destinations")
    s_post, d_post = http_try("POST", "/api/destination-delete", {"id": "SECRET-request-body"}, csrf=TOKEN)
finally:
    app.destinations.public, app.destinations.delete = real_public, real_delete
crash_log = [a["detail"] for a in app.monitor.activity if a["kind"] == "error" and "RuntimeError" in a["detail"]]
check("GET 里出了没人接的意外：500 + 通用提示，不带异常文字", s_get == 500 and isinstance(d_get, dict) and d_get.get("error") and "SECRET" not in json.dumps(d_get, ensure_ascii=False), (s_get, d_get))
check("POST 里出了没人接的意外：500 + 通用提示，不带异常文字", s_post == 500 and isinstance(d_post, dict) and d_post.get("error") and "SECRET" not in json.dumps(d_post, ensure_ascii=False), (s_post, d_post))
check("意外只记异常类名，不记请求内容和聊天内容", len(crash_log) == 2 and "SECRET" not in json.dumps(app.monitor.activity, ensure_ascii=False), (crash_log, app.monitor.activity[-3:]))
check("意外之后控制台照常回应", http("GET", "/api/destinations")[0] == 200, None)
# 查询历史：120 条消息，按 50 条一页往前翻
many = ["[2026-12-01 %02d:%02d] 张三: 第%d条%s" % (8 + i // 60, i % 60, i, " 关键" if i % 40 == 0 else "") for i in range(120)]
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": 1000}],
           "history": {"群A": {"messages": many}, "群B": {"messages": ["[2026-12-01 07:00] 李四: 关键在这"]}}})
s, d = http("POST", "/api/history", {"chat": "群A"}, csrf=TOKEN)
check("history 第一页是最新 50 条、正序", s == 200 and len(d["messages"]) == 50 and d["messages"][-1]["text"].startswith("第119条")
      and d["messages"][0]["text"] == "第70条" and d["has_more"] and d["title"] == "群A", d.get("messages", [])[:1])
s, d = http("POST", "/api/history", {"chat": "群A", "offset": 100}, csrf=TOKEN)
check("history 翻到底 has_more=False", s == 200 and len(d["messages"]) == 20 and d["messages"][0]["text"].startswith("第0条")
      and not d["has_more"], (s, len(d.get("messages", []))))
s, d = http("POST", "/api/history", {"chat": "群A", "start": "2026-12-01", "end": "2026-12-02", "type": "text"}, csrf=TOKEN)
argv = Path(STATE + ".argv").read_text().splitlines()[-1]
check("history 透传起止日期和类型", s == 200 and "--start-time" in argv and "--end-time" in argv and '"--type", "text"' in argv, argv)
s, d = http("POST", "/api/history", {"keyword": "关键"}, csrf=TOKEN)
check("关键词不选会话 = 搜全部会话", s == 200 and d["search"] and {m["chat"] for m in d["messages"]} == {"群A", "群B"}, d)
s, d = http("POST", "/api/history", {"chat": "群A", "keyword": "关键"}, csrf=TOKEN)
check("关键词限定会话", s == 200 and len(d["messages"]) == 3 and all(m["chat"] == "群A" for m in d["messages"]), d)
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": 1000},
                        {"chat": "brandsessionholder", "username": "brandsessionholder", "timestamp": 999},
                        {"chat": "@opencustomerservicemsg", "username": "@opencustomerservicemsg", "timestamp": 998},
                        {"chat": "旧公众号", "username": "gh_old", "timestamp": 1}],
           "history": {"群A": {"messages": many}, "群B": {"messages": ["[2026-12-01 07:00] 李四: 关键在这"]}, "旧公众号": {"empty": True}}})
s, d = http("GET", "/api/sessions")
check("会话列表不列文件夹入口（订阅号消息等）", s == 200 and [x["username"] for x in d["sessions"]] == ["a@chatroom", "gh_old"], d)
s, d = http("POST", "/api/history", {"chat": "旧公众号"}, csrf=TOKEN)
check("一条消息都没存的会话显示为空，不报错", s == 200 and d["messages"] == [] and d["title"] == "旧公众号" and not d["has_more"], (s, d))
s, d = http("POST", "/api/history", {"chat": "不存在的群"}, csrf=TOKEN)
check("真找不到的会话照常报错", s == 502 and "找不到聊天对象" in d.get("error", ""), (s, d))
s, d = http("POST", "/api/history", {}, csrf=TOKEN)
check("没会话也没关键词 400", s == 400, (s, d))
s, d = http("POST", "/api/history", {"chat": "群A", "type": "evil"}, csrf=TOKEN)
check("非法类型 400", s == 400, (s, d))
s, d = http("POST", "/api/history", {"chat": "群A", "keyword": "--limit"}, csrf=TOKEN)
check("关键词以 - 开头 400", s == 400, (s, d))
s, d = http("POST", "/api/history", {"chat": "群A", "offset": -1}, csrf=TOKEN)
check("负 offset 400", s == 400, (s, d))
s, d = http("POST", "/api/export", {"chat": "群A", "format": "txt"}, csrf=TOKEN)
check("导出 txt 全量", s == 200 and d["count"] == 120 and d["filename"].endswith(".txt") and d["content"].count("\n[2026-12-01") == 120
      and not d["truncated"], (s, d.get("count")))
s, d = http("POST", "/api/export", {"keyword": "关键", "format": "md"}, csrf=TOKEN)
check("导出 md 关键词结果带会话名", s == 200 and d["count"] == 4 and d["content"].startswith("# ") and "群B" in d["content"], (s, d))
s, d = http("POST", "/api/export", {"chat": "群A", "format": "exe"}, csrf=TOKEN)
check("非法导出格式 400", s == 400, (s, d))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4A&limit=2")
check("/api/messages：结构化记录，最新的在后，内部字段去掉", s == 200 and d["schema"] == "wechat-message/1" and d["count"] == 2
      and d["has_more"] and d["messages"][-1]["text"].startswith("第119条") and not any("_line" in x for x in d["messages"]), (s, d))
check("/api/messages 走结构化记录", Path(STATE + ".argv").read_text().splitlines()[-1].endswith('"json"]'), None)
argv = Path(STATE + ".argv").read_text().splitlines()[-1]
check("/api/messages：往前多取 20 条，这页开头的组号接上上一页（张三每分钟一条，整串一组）",
      '"--limit", "22"' in argv and d["messages"][0]["group"]["index"] > 0
      and d["messages"][0]["group"]["id"] == d["messages"][1]["group"]["id"] != d["messages"][0]["id"], (argv, [x.get("group") for x in d["messages"]]))
s, d = http("GET", "/api/messages?keyword=%E5%85%B3%E9%94%AE")
check("/api/messages：关键词搜全部会话", s == 200 and d["count"] == 4 and {x["chat"]["name"] for x in d["messages"]} == {"群A", "群B"}, (s, d))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4A&limit=0")
s2, d2 = http("GET", "/api/messages")
s3, d3 = http("GET", "/api/messages?chat=%E7%BE%A4A", host=False)
check("/api/messages：limit 不对、没会话 400，别的 Host 403", s == 400 and s2 == 400 and s3 == 403, (s, d, s2, d2, s3))
s, d = http("POST", "/api/export", {"chat": "群A", "format": "json", "start": "2026-12-01"}, csrf=TOKEN)
import zipfile
saved_zip = Path(d.get("saved", "/nonexistent"))
with zipfile.ZipFile(saved_zip) as z:
    doc = json.loads(z.read("messages.json"))
check("导出 JSON：存进「下载」的 zip，messages.json 带条件和全部记录", s == 200 and saved_zip.parent == wr.EXPORT_DIR
      and d["count"] == 120 and doc["schema"] == "wechat-message/1" and doc["count"] == 120 and doc["query"]["start"] == "2026-12-01"
      and not any("_line" in x for x in doc["messages"]) and not list(wr.EXPORT_DIR.glob("*.part")), (s, d))
check("导出 JSON：每条带分组", all("group" in x for x in doc["messages"]) and doc["messages"][1]["group"]["id"] == doc["messages"][0]["id"],
      doc["messages"][:2])
# 导出链接：整个会话的链接按月列，进群前存过的放最前面
import wechat_links
LINKS_C = ["[2026-11-30 10:00] 张三: 看这篇 https://mp.weixin.qq.com/s/x1", "[2026-12-01 09:00] 李四: 标题乙 https://mp.weixin.qq.com/s/x2",
           "[2026-12-01 09:05] 王五: 再发一次 https://mp.weixin.qq.com/s/x1"]
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": 1000}],
           "history": {"群A": {"messages": many}, "群B": {"messages": ["[2026-12-01 07:00] 李四: 关键在这"]}, "群C": {"messages": LINKS_C}}})
s, d = http("POST", "/api/export-links", {"chat": "群C"}, csrf=TOKEN)
check("导出链接：按月分组、计数", s == 200 and d["count"] == 3 and d["unique"] == 2 and d["before"] == 0
      and d["filename"].startswith("群C-链接-") and "## 2026-11" in d["content"] and "进群前" not in d["content"], (s, d))
wechat_links.save_before(app.links_before, "群C", ["- 12-11 23:18 · [文章甲](<https://mp.weixin.qq.com/s/a>)"])
s, d = http("POST", "/api/export-links", {"chat": "群C"}, csrf=TOKEN)
check("导出链接：存过的进群前自动放最前面", s == 200 and d["before"] == 1
      and d["content"].index("## 进群前") < d["content"].index("## 2026-11"), (s, d))
s, d = http("POST", "/api/export-links", {"keyword": "x"}, csrf=TOKEN)
check("导出链接：没选会话 400", s == 400, (s, d))
s, d = http("POST", "/api/destination-add",
            {"name": "bot", "type": "webhook", "url": "https://b.example/h", "content": "records"}, csrf=TOKEN)
check("destination-add 经 handler", s == 200 and d.get("secret"), d)
s, d = http("GET", "/api/destinations")
check("destinations GET", s == 200 and len(d["destinations"]) == 1, d)
s, d = http("GET", "/api/state")
check("state 带目的地列表（不含 secret）", len(d.get("destinations", [])) == 1 and "secret" not in json.dumps(d["destinations"]), d)
BOT = app.destinations.public()[0]["id"]

# ---------- 控制台接口：收件箱、已读、收藏、手动发送、事件、定位到某条 ----------
def mrec(n, ts, links=(), chat=("a@chatroom", "群A"), text="正文"):
    return {"schema": "wechat-message/1", "id": "%s:%d" % (chat[0], n), "server_id": "", "monitor": {"id": GID, "name": "情报"},
            "chat": {"id": chat[0], "name": chat[1], "kind": "group"}, "sender": {"id": "wxid_z", "name": "张三"},
            "time": "2026-12-01T09:00:00+08:00", "timestamp": ts, "type": "text", "text": text, "links": list(links),
            "wechat_type": 1, "wechat_subtype": 0, "media": {"kind": "image", "available": True, "url": "/api/media?k=img&p=x&v=full"}}
sph = lambda code: {"url": "https://weixin.qq.com/sph/" + code, "kind": "channels", "from": "card"}
s, d = http("POST", "/api/group-save", {"name": "第二组", "chats": ["wxid_z"]}, csrf=TOKEN)
G2 = d.get("group", {}).get("id")
s, d = http("POST", "/api/group-save", {"name": "空组", "chats": ["wxid_z"]}, csrf=TOKEN)
G3 = d.get("group", {}).get("id")
app.inbox.add(GID, [mrec(1, 1000), mrec(2, 2000, [sph("AAAA1111")]), mrec(3, 3000, [sph("BBBB2222")]), mrec(4, 4000, [sph("CCCC3333")]),
                    mrec(5, 5000, [sph("DDDD4444")]), mrec(6, 6000, [sph("EEEE5555")]), mrec(7, 7000, [sph("FFFF6666")])])
app.inbox.add(G2, [mrec(1, 1000), mrec(8, 8000, chat=("wxid_z", "张三"))])  # 1 号两个组都有
job = lambda code, state: {"id": code, "state": state, "stage": "", "done": 0, "total": 0, "error": "", "folder": ""}
app.channels.jobs = [job("AAAA1111", "完成"), job("BBBB2222", "进行中"), job("CCCC3333", "失败"), job("DDDD4444", "排队"),
                     job("EEEE5555", "要登录"), job("FFFF6666", "完成")]  # F 说完成了，但文件夹不在
(app.channels.out_dir / "demo").mkdir()
(app.channels.out_dir / "demo" / "meta.json").write_text(json.dumps({"id": "AAAA1111", "share_url": "https://weixin.qq.com/sph/AAAA1111"}))
s, d = http("GET", "/api/inbox")
ids = [x["id"] for x in d.get("items", [])]
check("/api/inbox 默认看未读、新的在前，各组未读数带 0（空组也在）", s == 200 and not d["has_more"] and d["unread"] == {"all": 8, GID: 7, G2: 2, G3: 0}
      and ids == ["wxid_z:8"] + ["a@chatroom:%d" % n for n in range(7, 0, -1)], (s, ids, d.get("unread")))
by_id = {x["id"]: x for x in d.get("items", [])}
check("/api/inbox 每条带已读、收藏、所属组、投递结果", by_id["a@chatroom:1"]["read"] is False and by_id["a@chatroom:1"]["starred"] is False
      and by_id["a@chatroom:1"]["groups"] == [GID, G2] and by_id["a@chatroom:1"]["deliveries"] == [], by_id.get("a@chatroom:1"))
check("视频号下载状态：已下载 / 下载中 / 失败 / 排队 / 要登录；完成了但文件夹不在、没链接、没任务的都是空",
      {k: v.get("channels_state") for k, v in by_id.items()} == {"a@chatroom:1": "", "a@chatroom:2": "已下载", "a@chatroom:3": "下载中",
      "a@chatroom:4": "失败", "a@chatroom:5": "排队", "a@chatroom:6": "要登录", "a@chatroom:7": "", "wxid_z:8": ""},
      {k: v.get("channels_state") for k, v in by_id.items()})
multi = [{"links": [sph("AAAA1111"), sph("CCCC3333")]}, {"links": [sph("AAAA1111"), sph("FFFF6666")]},
         {"links": [{"url": "https://mp.weixin.qq.com/s/x", "kind": "article"}, sph("ZZZZ0000")]}, {}]
app.channels_states(multi)
check("一条里几个视频号链接：挑最要紧的状态（失败 > 已下载）；非视频号链接、没链接都是空",
      [x["channels_state"] for x in multi] == ["失败", "已下载", "", ""], [x["channels_state"] for x in multi])
saved_jobs = app.channels.jobs
app.channels.jobs = [job("AAAA1111", "失败"), job("AAAA1111", "完成")]  # 先失败、后来重下成功了：以最近一次为准
again = [{"links": [sph("AAAA1111")]}]
app.channels_states(again)
app.channels.jobs = [job("AAAA1111", "完成"), job("AAAA1111", "失败")]
latest_failed = [{"links": [sph("AAAA1111")]}]
app.channels_states(latest_failed)
app.channels.jobs = saved_jobs
check("同一个短码有几次任务：以最近一次的状态为准", again[0]["channels_state"] == "已下载" and latest_failed[0]["channels_state"] == "失败",
      (again, latest_failed))
s, d = http("GET", "/api/inbox?view=all&limit=3")
s2, d2 = http("GET", "/api/inbox?view=all&limit=3&before=%d" % 6000)
check("/api/inbox 分页：limit 一页、has_more、before 往前翻", s == 200 and len(d["items"]) == 3 and d["has_more"] and d["items"][-1]["id"] == "a@chatroom:6"
      and s2 == 200 and [x["id"] for x in d2["items"]] == ["a@chatroom:5", "a@chatroom:4", "a@chatroom:3"] and d2["has_more"], (d, d2))
s, d = http("GET", "/api/inbox?group=" + G2)
s2, d2 = http("GET", "/api/inbox?group=" + G3)
s3, d3 = http("GET", "/api/inbox?group=")
check("/api/inbox 按组看；空组是空的；group 为空 = 全部", s == 200 and [x["id"] for x in d["items"]] == ["wxid_z:8", "a@chatroom:1"]
      and s2 == 200 and d2["items"] == [] and not d2["has_more"] and s3 == 200 and len(d3["items"]) == 8, (d, d2))
bad = {"view 不对": "view=nope", "limit=0": "limit=0", "limit 超过 200": "limit=201", "limit 不是数字": "limit=x", "before 不是数字": "before=x"}
check("/api/inbox 参数不对 400", all(http("GET", "/api/inbox?" + q)[0] == 400 for q in bad.values()),
      {k: http("GET", "/api/inbox?" + q) for k, q in bad.items() if http("GET", "/api/inbox?" + q)[0] != 400})
check("/api/inbox 别的 Host 403", http("GET", "/api/inbox", host=False)[0] == 403, None)
s, d = http("GET", "/api/state")
check("/api/state 带总未读数", s == 200 and d.get("unread") == 8, d.get("unread"))
real_unread, real_setup = app.inbox.unread_total, pipeline.setup_status
def locked(*a):
    raise sqlite3.OperationalError("database is locked")
app.inbox.unread_total = locked
s, d = http("GET", "/api/state")
check("/api/state：收件箱读不出来时未读数给 0，状态照常返回", s == 200 and d.get("unread") == 0 and "setup" in d and "error" not in d, (s, d.get("unread")))
def no_wechat(cli):
    raise pipeline.PipelineError("读取微信数据失败")
pipeline.setup_status = no_wechat  # 走 PipelineError 的回退分支
s, d = http("GET", "/api/state")
pipeline.setup_status = real_setup
app.inbox.unread_total = real_unread
check("/api/state 回退分支（微信读不了）里收件箱出错也只是 0", s == 200 and d.get("unread") == 0 and "读取微信数据失败" in d.get("error", ""), (s, d))
s, d = http("GET", "/api/state")
check("收件箱恢复后未读数照旧", d.get("unread") == 8, d.get("unread"))

s, d = http("POST", "/api/inbox-star", {"id": "a@chatroom:2", "on": True}, csrf=TOKEN)
s2, d2 = http("GET", "/api/inbox?view=starred")
check("inbox-star 收藏后星标视图里有", s == 200 and d == {"ok": True} and [x["id"] for x in d2["items"]] == ["a@chatroom:2"]
      and d2["items"][0]["starred"] is True, (s, d, d2))
s, d = http("POST", "/api/inbox-star", {"id": "a@chatroom:2", "on": False}, csrf=TOKEN)
check("inbox-star 取消收藏", s == 200 and http("GET", "/api/inbox?view=starred")[1]["items"] == [], (s, d))
s, d = http("POST", "/api/inbox-star", {"id": "没有这条", "on": True}, csrf=TOKEN)
check("inbox-star 不存在的 id 400", s == 400 and "不在收件箱" in d["error"], (s, d))
check("inbox-star 缺 id、on 不是布尔值 400，没令牌 403", http("POST", "/api/inbox-star", {"on": True}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-star", {"id": "a@chatroom:2", "on": "yes"}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-star", {"id": "a@chatroom:2", "on": True})[0] == 403, None)

sent.clear()
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:2", "dest": BOT}, csrf=TOKEN)
body = json.loads(sent[-1]["body"]) if sent else {}
check("inbox-send 成功：投给这一个目的地，返回 ok、detail、name", s == 200 and d == {"ok": True, "detail": "HTTP 200", "name": "bot"}
      and len(sent) == 1 and sent[0]["url"] == "https://b.example/h", (s, d, sent))
check("inbox-send 带的是这条记录和它的会话（不带控制台取文件的地址）", body.get("messages", [{}])[0].get("id") == "a@chatroom:2"
      and body["session"] == {"chat": "群A", "username": "a@chatroom"} and body["messages"][0]["media"] == {"kind": "image", "available": True}, body)
s, d = http("GET", "/api/inbox?view=all")
sent_to = {x["id"]: x["deliveries"] for x in d["items"]}["a@chatroom:2"]
check("inbox-send 成功的结果记进这条的投递（「全部」里看得到）", len(sent_to) == 1 and sent_to[0]["id"] == BOT and sent_to[0]["ok"] and sent_to[0]["detail"] == "HTTP 200"
      and sent_to[0]["name"] == "bot", sent_to)
in_group = lambda: {x["id"]: x["deliveries"] for x in http("GET", "/api/inbox?view=all&group=" + GID)[1]["items"]}["a@chatroom:2"]
check("inbox-send 的结果在这条所在的组视图里也看得到", [(x["id"], x["ok"], x["detail"]) for x in in_group()] == [(BOT, True, "HTTP 200")], in_group())
real_urlopen_dest = dest.urlopen
def down(req, timeout=None):
    raise dest.URLError("refused")
dest.urlopen = down
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:2", "dest": BOT}, csrf=TOKEN)
dest.urlopen = real_urlopen_dest
check("inbox-send 失败是 200，ok 为 false 并带原因", s == 200 and d["ok"] is False and d["detail"] == "连接失败" and d["name"] == "bot", (s, d))
sent_to = {x["id"]: x["deliveries"] for x in http("GET", "/api/inbox?view=all")[1]["items"]}["a@chatroom:2"]
check("inbox-send 失败的结果也记进投递，盖掉上一次的（组视图里也是）", len(sent_to) == 1 and sent_to[0]["ok"] is False and sent_to[0]["detail"] == "连接失败"
      and [(x["ok"], x["detail"]) for x in in_group()] == [(False, "连接失败")], (sent_to, in_group()))
check("inbox-send 记在组 manual 下", [r[0] for r in sqlite3.connect(app.inbox.path).execute(
      "SELECT DISTINCT group_id FROM deliveries WHERE msg_id = 'a@chatroom:2'")] == ["manual"], None)
check("inbox-send 消息或目的地不存在 400，缺字段 400，没令牌 403", http("POST", "/api/inbox-send", {"id": "没有这条", "dest": BOT}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-send", {"id": "a@chatroom:2", "dest": "gone"}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-send", {"id": "a@chatroom:2"}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-send", {"id": "a@chatroom:2", "dest": BOT})[0] == 403 and len(sent) == 1, len(sent))
real_record = app.inbox.record_delivery
def full_disk(*a):
    raise sqlite3.OperationalError("database or disk is full")
app.inbox.record_delivery = full_disk
before_n = len(app.monitor.activity)
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:2", "dest": BOT}, csrf=TOKEN)
app.inbox.record_delivery = real_record
note = app.monitor.activity[-1] if len(app.monitor.activity) > before_n else {}
check("inbox-send 发出去了但结果记不进收件箱：仍是 200 和真实结果，不让用户重发", s == 200 and d == {"ok": True, "detail": "HTTP 200", "name": "bot"} and len(sent) == 2, (s, d, len(sent)))
check("……记一条活动，不带聊天内容；收件箱里的投递没变", len(app.monitor.activity) == before_n + 1 and note.get("kind") == "error" and "收件箱" in note.get("detail", "")
      and "群A" not in json.dumps(note, ensure_ascii=False) and "正文" not in json.dumps(note, ensure_ascii=False)
      and [(x["ok"], x["detail"]) for x in in_group()] == [(False, "连接失败")], (note, in_group()))

s, d = http("GET", "/api/events")
seq0 = d.get("seq", -1)
check("/api/events 不带 after 只给最新游标", s == 200 and d.get("events") == [] and isinstance(seq0, int) and seq0 >= 0, d)
app.inbox.add_event("message", "群A · 张三：新", GID, "a@chatroom:1")
s, d = http("GET", "/api/events?after=%d" % seq0)
check("/api/events?after= 给游标之后的事件和新游标", s == 200 and d["seq"] == seq0 + 1 and [e["text"] for e in d["events"]] == ["群A · 张三：新"], (s, d))
check("/api/events after 不对 400，别的 Host 403", http("GET", "/api/events?after=x")[0] == 400 and http("GET", "/api/events?after=-1")[0] == 400
      and http("GET", "/api/events", host=False)[0] == 403, None)

s, d = http("POST", "/api/inbox-read", {"ids": ["a@chatroom:1"]}, csrf=TOKEN)
check("inbox-read 按 id 标已读，返回各组未读数（共有的那条在两个组里都算）", s == 200 and d == {"unread": {"all": 7, GID: 6, G2: 1, G3: 0}}, (s, d))
s, d = http("POST", "/api/inbox-read", {"group": G2}, csrf=TOKEN)
check("inbox-read 按组标已读后未读数变", s == 200 and d == {"unread": {"all": 6, GID: 6, G2: 0, G3: 0}}, (s, d))
s, d = http("GET", "/api/inbox")
check("标了已读的不在未读视图里", [x["id"] for x in d["items"]] == ["a@chatroom:%d" % n for n in range(7, 1, -1)] and d["unread"]["all"] == 6, d)
s, d = http("POST", "/api/inbox-read", {"group": "all"}, csrf=TOKEN)
check("inbox-read group=all 全部标已读", s == 200 and d == {"unread": {"all": 0, GID: 0, G2: 0, G3: 0}}
      and http("GET", "/api/state")[1]["unread"] == 0, (s, d))
check("inbox-read 什么都没指定、ids 不是 id 列表 400，没令牌 403", http("POST", "/api/inbox-read", {}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-read", {"ids": "a"}, csrf=TOKEN)[0] == 400 and http("POST", "/api/inbox-read", {"ids": [1]}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-read", {"group": 5}, csrf=TOKEN)[0] == 400 and http("POST", "/api/inbox-read", {"group": "all"})[0] == 403, None)
check("inbox-read 空的 ids 不算错（页面没有可标的时照发）", http("POST", "/api/inbox-read", {"ids": []}, csrf=TOKEN)[0] == 200, None)
for gid in (G2, G3):
    http("POST", "/api/group-delete", {"id": gid}, csrf=TOKEN)

# 控制台启动时清一次过期消息（线程没起来也要清）；清理出意外不让控制台起不来
def cfg_in(folder):  # 设置里的位置指到临时目录
    folder.joinpath("settings.json").write_text(json.dumps({"archive_dir": str(folder / "a"), "channels_dir": str(folder / "c"), "retention_days": 30}))
    return folder / "config.json"
cd = tmpdir()
cfg_in(cd)
pre = wechat_inbox.Inbox(cd / "inbox.db")
pre.add("g", [mrec(1, int(time.time()) - 40 * 86400), mrec(2, int(time.time()))])
srv2, app2 = web.make_server(cd / "config.json", 0)
srv2.server_close()
check("控制台启动时清一次：过期的没了，新的在", [x["id"] for x in app2.inbox.list(None, "all", None, 50)["items"]] == ["a@chatroom:2"], None)
saved_cleanup = monitor.Monitor.cleanup
def boom(self, now):
    raise RuntimeError("清理炸了")
monitor.Monitor.cleanup = boom
try:
    srv3, app3 = web.make_server(cfg_in(tmpdir()), 0)
    srv3.server_close()
    started = True
except Exception as e:
    started = repr(e)
monitor.Monitor.cleanup = saved_cleanup
check("启动时清理出意外只记一条，控制台照常起来", started is True and any("清理" in a["detail"] and a["kind"] == "error" for a in app3.monitor.activity), started)

# 先绑端口、再起监控和清理：端口被占（第二次误启动）时不能清理、不能起监控线程，收件箱也不碰
import errno
calls = {"resume": 0, "cleanup": 0}
real_resume, real_cleanup = monitor.Monitor.resume, monitor.Monitor.cleanup
def count_resume(self):
    calls["resume"] += 1
    return real_resume(self)
def count_cleanup(self, now):
    calls["cleanup"] += 1
    return real_cleanup(self, now)
monitor.Monitor.resume, monitor.Monitor.cleanup = count_resume, count_cleanup
busy_sock, busy_cfg = socket.socket(), cfg_in(tmpdir())
busy_sock.bind(("127.0.0.1", 0))
busy_sock.listen()
try:
    web.make_server(busy_cfg, busy_sock.getsockname()[1])
    bind_error = None
except OSError as e:
    bind_error = e.errno
finally:
    busy_sock.close()
    busy_calls = dict(calls)
    monitor.Monitor.resume, monitor.Monitor.cleanup = real_resume, real_cleanup
check("端口被占：照常抛 EADDRINUSE，resume 和启动清理都没跑，收件箱也没建", bind_error == errno.EADDRINUSE and busy_calls == {"resume": 0, "cleanup": 0}
      and not busy_cfg.with_name("inbox.db").exists(), (bind_error, busy_calls, list(busy_cfg.parent.iterdir())))
monitor.Monitor.resume, monitor.Monitor.cleanup = count_resume, count_cleanup
calls.update(resume=0, cleanup=0)
try:
    srv4, app4 = web.make_server(cfg_in(tmpdir()), 0)
    srv4.server_close()
finally:
    monitor.Monitor.resume, monitor.Monitor.cleanup = real_resume, real_cleanup
check("端口绑上之后 resume 和启动清理各跑一次", calls == {"resume": 1, "cleanup": 1}, calls)
# 启动清理做完记下清理时间：线程第一次醒来（5 秒后）不用再清一遍，两遍同时删同一批文件
run_dir = tmpdir()
cfg_run = cfg_in(run_dir)
run_dir.joinpath("monitor-state.json").write_text(json.dumps({"groups": [{
    "id": "gr", "name": "跑着", "chats": ["a@chatroom"], "destinations": [], "types": [], "include": [], "exclude": [], "senders": [],
    "archive": False, "channels": False, "running": True}]}))
t_start = time.time()
srv5, app5 = web.make_server(cfg_run, 0)
srv5.server_close()
app5.monitor.request_stop(remember=False)
check("启动清理之后清理时间是启动那一刻（线程已起来，不再清第二遍）", app5.monitor.worker is not None
      and t_start <= app5.monitor.last_cleanup <= time.time(), (t_start, app5.monitor.last_cleanup))

# 查询历史：at = 取到这一秒为止的一页，focus = 这一分钟里最后一条的行号
set_state({**json.loads(Path(STATE).read_text()), "history": {**json.loads(Path(STATE).read_text())["history"], "群H": {"messages": [
    "[2026-12-01 09:08] 张三: 甲", "[2026-12-01 09:09] 张三: 乙", "[2026-12-01 09:10] 张三: 丙", "[2026-12-01 09:10] 李四: 丁",
    "[2026-12-01 09:11] 张三: 戊"]}}})
AT = lambda h, m, s=0: int(datetime(2026, 12, 1, h, m, s).timestamp())
s, d = http("POST", "/api/history", {"chat": "群H", "at": AT(9, 10, 30), "end": "2026-12-05"}, csrf=TOKEN)
argv = Path(STATE + ".argv").read_text().splitlines()[-1]
check("history 带 at：用 --end-time 取到这一秒，盖过 end", s == 200 and '"--end-time", "2026-12-01 09:10:30"' in argv and "2026-12-05" not in argv, (s, argv))
check("history 带 at：focus 是这一分钟里最后一条的行号", d.get("focus") == 3 and d["messages"][3]["text"] == "丁", d.get("focus"))
s, d = http("POST", "/api/history", {"chat": "群H", "at": AT(9, 8)}, csrf=TOKEN)
check("history at：focus 可以是第 0 条", s == 200 and d.get("focus") == 0, d.get("focus"))
s, d = http("POST", "/api/history", {"chat": "群H", "at": AT(10, 0)}, csrf=TOKEN)
check("history at：这一分钟一条都没有，focus 是 null", s == 200 and "focus" in d and d["focus"] is None, d)
s, d = http("POST", "/api/history", {"chat": "群H"}, csrf=TOKEN)
check("history 不带 at 就没有 focus", s == 200 and "focus" not in d, d)
check("history at 不合理 400（不是整数、布尔值、负数、超出合理范围）", all(http("POST", "/api/history", {"chat": "群H", "at": v}, csrf=TOKEN)[0] == 400
      for v in ("2026-12-01", 1.5, True, -1, 10 ** 12)), None)

web.ASSETS["/js/nope.js"] = ("js/nope.js", "text/javascript")  # 登记了、文件不在
s, d = http("GET", "/js/nope.js")
del web.ASSETS["/js/nope.js"]
check("登记了但文件不在的静态资源：404 JSON，不是异常", s == 404 and d == {"error": "页面不存在。"}, (s, d))
check("inbox.js、group-editor.js 登记了（text/javascript）", web.ASSETS.get("/js/inbox.js") == ("js/inbox.js", "text/javascript")
      and web.ASSETS.get("/js/group-editor.js") == ("js/group-editor.js", "text/javascript"), None)
for asset in ("/", "/app.js", "/style.css", "/icon.svg", "/js/core.js", "/js/sessions.js", "/js/history.js", "/js/channels.js", "/js/destinations.js", "/js/inbox.js", "/js/group-editor.js", "/js/settings.js"):
    a, b = socket.socketpair()
    t = threading.Thread(target=Handler, args=(b, ("test", 0), server)); t.start()
    a.sendall(("GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n\r\n" % (asset, PORT)).encode())
    t.join(); b.close()
    head = a.recv(64); a.close()
    check("静态资源 %s 200" % asset, head.startswith(b"HTTP/1.0 200") or head.startswith(b"HTTP/1.1 200"), head)
def raw_get(path, extra=""):
    a, b = socket.socketpair()
    t = threading.Thread(target=Handler, args=(b, ("test", 0), server)); t.start()
    a.sendall(("GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n%s\r\n" % (path, PORT, extra)).encode())
    t.join(); b.close()
    raw = b""
    while chunk := a.recv(65536):
        raw += chunk
    a.close()
    head, body = raw.split(b"\r\n\r\n", 1)
    return int(head.split(b" ", 2)[1]), head.decode("latin-1"), body

argv_log = Path(STATE + ".argv")
s, d = http("POST", "/api/history", {"chat": "群A"}, csrf=TOKEN)
check("查询历史带媒体标记开关", argv_log.read_text().splitlines()[-1].endswith('"media"]'), argv_log.read_text().splitlines()[-1])
s, d = http("POST", "/api/export", {"chat": "群A", "format": "txt"}, csrf=TOKEN)
check("导出不带媒体标记", not argv_log.read_text().splitlines()[-1].endswith('"media"]'), None)
saved = wm.msg_dir, wm.load_key
wm.msg_dir, wm.load_key = (lambda db_dir="": msg), (lambda: (KEY, 0x5A))
from urllib.parse import quote
st, head, body = raw_get("/api/media?k=img&p=%s&v=thumb" % quote(rel))
check("media 图片 200 + 正确类型 + 私有缓存", st == 200 and body == pic and "image/jpeg" in head and "private" in head
      and "Cross-Origin-Resource-Policy: same-origin" in head, head)
st, head, body = raw_get("/api/media?k=finder&p=%s&v=thumb" % feed_token)
check("media 视频号封面 200（本机那张）", st == 200 and body == pic and "image/jpeg" in head, head)

# ---------- 视频号下载：元宝 ----------
import wechat_yuanbao as yb
yb.COOKIE_FILE = tmpdir() / "yuanbao.cookie"
check("分享链接：两种链接都认、去重", yb.share_ids("看 https://weixin.qq.com/sph/AbC123x 和 https://channels.weixin.qq.com/finder-preview/pages/sph?id=Zz9_k-1 "
                                       "又一遍 https://weixin.qq.com/sph/AbC123x") == ["AbC123x", "Zz9_k-1"]
      and yb.share_ids("[视频号] 作者：描述") == [], None)
check("登录态：匿名访客（a_ 开头）不算", yb.logged_in("hy_user=u1; hy_token=t") and not yb.logged_in("hy_user=a_xx; hy_token=t")
      and not yb.logged_in("hy_user=u1"), None)
check("不是登录后的 Cookie 不存", _raises(lambda: yb.save_cookie("hy_user=a_1; hy_token=x"), ValueError) and not yb.COOKIE_FILE.exists(), None)
yb.save_cookie("hy_user=u1;  hy_token=t1\n")
check("Cookie 存成 600、读得回来", yb.load_cookie() == "hy_user=u1; hy_token=t1" and oct(yb.COOKIE_FILE.stat().st_mode & 0o777) == "0o600", None)
src = tmpdir() / "v.mp4"
src.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"x" * 100)
dst = tmpdir() / "out.mp4"
check("下载：开头是 mp4 才留下", yb.download(src.as_uri(), dst) == 112 and dst.read_bytes() == src.read_bytes()
      and not dst.with_name("out.mp4.part").exists(), None)
bad = tmpdir() / "bad.mp4"
bad.write_bytes(b"<html>blocked</html>")
dst2 = tmpdir() / "out2.mp4"
check("下载：不是 mp4 就不留半截", _raises(lambda: yb.download(bad.as_uri(), dst2), yb.YuanbaoError)
      and not dst2.exists() and not dst2.with_name("out2.mp4.part").exists(), None)

import io, ssl, urllib.error, urllib.request
real_urlopen, yb.RETRY_WAIT = urllib.request.urlopen, 0
calls = []
def flaky(req, timeout=None):
    calls.append(1)
    if len(calls) < 3:
        raise urllib.error.URLError(ssl.SSLEOFError())
    return io.BytesIO(b'{"error":{"code":"20001","message":"token\xe6\x97\xa0\xe6\x95\x88"}}')
urllib.request.urlopen = flaky
check("网络：连上前断掉会重试；元宝说 token 无效算要登录", _raises(lambda: yb._yuanbao("/api/x", {}, "hy_user=u1; hy_token=t"), yb.LoginRequired)
      and len(calls) == 3, calls)
def always_drop(req, timeout=None):
    calls.append(1)
    raise urllib.error.URLError(ssl.SSLEOFError())
calls.clear()
urllib.request.urlopen = always_drop
try:
    yb._yuanbao("/api/x", {}, "hy_user=u1; hy_token=t")
    dropped = None
except yb.YuanbaoError as e:
    dropped = e
check("网络：一直连不上，说连不上元宝，不当成过期", type(dropped) is yb.YuanbaoError and "连不上元宝" in str(dropped) and len(calls) == 3, (dropped, calls))
def denied(req, timeout=None):
    calls.append(1)
    raise urllib.error.HTTPError("https://yuanbao.tencent.com/api/x", 401, "Unauthorized", {}, None)
calls.clear()
urllib.request.urlopen = denied
check("网络：服务器回 401 不重试，算要登录", _raises(lambda: yb._yuanbao("/api/x", {}, "hy_user=u1; hy_token=t"), yb.LoginRequired)
      and len(calls) == 1, calls)
urllib.request.urlopen = real_urlopen

# 微信里转发给「元宝」后它回的链接：公开页里一层层 JSON 字符串，取元宝的回答和被问的视频号（同一轮在页面里出现好几次）
import io
feed_block = {"type": "finderFeed", "exportId": "export/UzFfTEST", "author": "作者乙", "content": "讲推理芯片", "duration": 95,
              "coverUrl": "https://wxapp.tc.qq.com/c"}
human = {"speaker": "human", "index": 1, "speechesV2": [{"content": [feed_block]}]}
ai = {"speaker": "ai", "index": 2, "speechesV2": [{"content": [{"type": "think", "msg": "想一想"}, {"type": "text", "msg": "要点：一、二。"}]}]}
next_data = {"props": {"pageProps": {"data": {"conversation_info": {
    "data": {"extra": json.dumps([human]), "chatInfo": [{"convs": [human]}]},
    "shareExtraDetailObj": {"chatInfo": [{"convs": [human, ai]}]}}}}}}
REPLY_PAGE = ('<html><script id="__NEXT_DATA__" type="application/json" crossorigin="anonymous">%s</script></html>'
              % json.dumps(next_data, ensure_ascii=False)).encode()
saved_open = yb._open
yb._open = lambda req, timeout: io.BytesIO(REPLY_PAGE if req.full_url.endswith("/wx/ct/f/AbcDef123") else b"<html></html>")
got = yb.reply_page("https://yb.tencent.com/wx/ct/f/AbcDef123")
check("元宝回复页：取回答（不要思考过程）和被问的视频号，重复的只留一份", got == {"url": "https://yb.tencent.com/wx/ct/f/AbcDef123",
      "answer": "要点：一、二。", "channels": [{"export_id": "export/UzFfTEST", "author": "作者乙", "description": "讲推理芯片",
      "duration": 95, "cover_url": "https://wxapp.tc.qq.com/c"}]}, got)
check("元宝回复页：别的地址不去开，格式变了说清楚", _raises(lambda: yb.reply_page("https://evil.example/wx/ct/f/AbcDef123"), yb.YuanbaoError)
      and _raises(lambda: yb.reply_page("https://yb.tencent.com/wx/ct/f/Changed99"), yb.YuanbaoError), None)
check("元宝回复链接单独归类", plus.links_of({"url": "https://yb.tencent.com/wx/ct/f/AbcDef123", "title": "元宝的回答"}, "")
      == [{"url": "https://yb.tencent.com/wx/ct/f/AbcDef123", "kind": "yuanbao", "from": "card", "title": "元宝的回答"}], None)
reply_recs = [{"id": "wxid_wi_x:2", "type": "link", "links": [{"url": "https://yb.tencent.com/wx/ct/f/AbcDef123", "kind": "yuanbao", "from": "card"}]},
              {"id": "wxid_wi_x:4", "type": "link", "links": [{"url": "https://yb.tencent.com/wx/ct/f/Changed99", "kind": "yuanbao", "from": "card"}]},
              {"id": "wxid_wi_x:5", "type": "text", "links": []}]
wr.add_yuanbao(reply_recs)
check("JSON：元宝的回复记录带上回答和视频号，取不到的写原因", reply_recs[0]["yuanbao"]["answer"] == "要点：一、二。"
      and reply_recs[0]["yuanbao"]["channels"][0]["export_id"] == "export/UzFfTEST"
      and reply_recs[1]["yuanbao"] == {"url": "https://yb.tencent.com/wx/ct/f/Changed99", "error": "元宝回复页的格式变了"}
      and "yuanbao" not in reply_recs[2], reply_recs)
yb._open = saved_open

yb_saved = yb.public_meta, yb.video_url, yb.download
fetched = []
yb.public_meta = lambda sid: {"id": sid, "share_url": yb.share_url(sid), "author": "作者/甲", "description": "讲端到端",
                              "create_time": ts, "cover_url": "https://wxapp.tc.qq.com/c", "notice": ""}
yb.video_url = lambda sid, cookie: "https://finder.video.qq.com/v"
def fake_download(url, path, progress=lambda done, total: None, referer=""):
    fetched.append(url)
    path.write_bytes(b"\x00\x00\x00\x18ftyp" if path.suffix == ".mp4" else pic)
    progress(1, 2)
    return 8
yb.download = fake_download
out = tmpdir()
stages = []
folder = yb.fetch("AbC123x", out, "c", lambda stage, done=0, total=0: stages.append(stage))
meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
check("全程：文件夹按日期_作者_短码，视频、封面、文案都在", folder.name == "%s_作者_甲_AbC123x" % datetime.fromtimestamp(ts).strftime("%Y-%m-%d")
      and (folder / "video.mp4").is_file() and (folder / "cover.jpg").is_file() and meta["description"] == "讲端到端"
      and "下载视频" in stages and "summary" not in meta and not (folder / "summary.md").exists(), (folder.name, meta, stages))
fetched.clear()
yb.fetch("AbC123x", out, "c")
check("再来一次不重下", fetched == [], fetched)
resolved = []
yb.video_url = lambda sid, cookie: resolved.append(sid) or "https://finder.video.qq.com/v"
yb.fetch("AbC123x", out, "c")
check("下过的不再找元宝解析", resolved == [], resolved)
yb.fetch("Other99", out, "c")
items = {i["id"]: i for i in yb.downloads(out)}
check("下载列表带文案和文件", set(items) == {"AbC123x", "Other99"} and items["AbC123x"]["description"] == "讲端到端"
      and items["AbC123x"]["video"] and items["AbC123x"]["cover"], items)
check("取文件只认下一层的视频和封面", yb.file_in(out, folder.name, "video.mp4") == folder / "video.mp4"
      and _raises(lambda: yb.file_in(out, "../x", "video.mp4"), yb.YuanbaoError)
      and _raises(lambda: yb.file_in(out, folder.name, "meta.json"), yb.YuanbaoError)
      and _raises(lambda: yb.file_in(out, ".hidden", "video.mp4"), yb.YuanbaoError), None)
def need_login(sid, cookie):
    raise yb.LoginRequired("元宝登录过期了，重新登录一下。")
yb.video_url = need_login
out3 = tmpdir()
check("要登录时不留空文件夹", _raises(lambda: yb.fetch("NoLogin1", out3, "c"), yb.LoginRequired) and not any(out3.iterdir()), None)
yb.public_meta, yb.video_url, yb.download = yb_saved

logged = [False]
def fake_fetch(sid, out_dir, cookie, progress):
    progress("下载视频", 1, 2)
    if sid == "NeedLogin1" and not logged[0]:
        raise yb.LoginRequired("元宝登录过期了，重新登录一下。")
    if sid == "Broken12":
        raise yb.YuanbaoError("这条视频放不了")
    (out_dir / sid).mkdir(exist_ok=True)
    return out_dir / sid
jobs = yb.Jobs(tmpdir(), fetch=fake_fetch, cookie=lambda: "c")
jobs.add("https://weixin.qq.com/sph/Good1234 https://weixin.qq.com/sph/Broken12")
jobs.thread.join(5)
state = {j["id"]: (j["state"], j["error"]) for j in jobs.status()}
check("排队下载：成功的完成，失败的记原因", state == {"Good1234": ("完成", ""), "Broken12": ("失败", "这条视频放不了")}, state)
jobs.add("https://weixin.qq.com/sph/NeedLogin1 https://weixin.qq.com/sph/Later123")
jobs.thread.join(5)
state = {j["id"]: j["state"] for j in jobs.status()}
check("登录过期就停，后面排着的也等登录", jobs.expired and state["NeedLogin1"] == "要登录" and state["Later123"] == "要登录", state)
logged[0] = True
jobs.resume()
jobs.thread.join(5)
state = {j["id"]: j["state"] for j in jobs.status()}
check("重新登录后接着下", not jobs.expired and state["NeedLogin1"] == "完成" and state["Later123"] == "完成", state)
check("没贴链接报错", _raises(lambda: jobs.add("[视频号] 作者：描述"), ValueError), None)

app.channels = yb.Jobs(tmpdir(), fetch=fake_fetch, cookie=lambda: "c")
s, d = http("GET", "/api/channels")
check("视频号页：登录状态、列表", s == 200 and d["yuanbao"] == {"logged_in": True, "expired": False} and d["items"] == [] and d["jobs"] == [], d)
s, d = http("POST", "/api/channels-add", {"text": "没有链接"}, csrf=TOKEN)
check("视频号页：没链接 400", s == 400 and "复制链接" in d.get("error", ""), d)
s, d = http("POST", "/api/channels-add", {"text": "https://weixin.qq.com/sph/Good1234"}, csrf=TOKEN)
app.channels.thread.join(5)
check("视频号页：贴链接排进队", s == 200 and d["added"] == 1 and app.channels.status()[0]["state"] == "完成", (s, d))
s, d = http("POST", "/api/yuanbao-cookie", {"cookie": "hy_user=a_anon; hy_token=x"}, csrf=TOKEN)
check("存 Cookie：匿名的 400", s == 400 and yb.load_cookie() == "hy_user=u1; hy_token=t1", (s, d))
s, d = http("POST", "/api/yuanbao-cookie", {"cookie": "hy_user=u2; hy_token=t2"}, csrf=TOKEN)
check("存 Cookie：登录后的存下", s == 200 and yb.load_cookie() == "hy_user=u2; hy_token=t2", (s, d))
done_dir = app.channels.out_dir / "2026-12-01_作者_Good1234"
done_dir.mkdir()
(done_dir / "cover.jpg").write_bytes(pic)
(done_dir / "video.mp4").write_bytes(b"\x00\x00\x00\x18ftypisom")
st, head, body = raw_get("/api/media?k=channels&p=%s&v=thumb" % quote(done_dir.name))
check("视频号封面 200", st == 200 and body == pic and "image/jpeg" in head, head)
st, head, body = raw_get("/api/media?k=channels&p=%s&v=full" % quote(done_dir.name))
check("视频号视频 200", st == 200 and "video/mp4" in head and body.startswith(b"\x00\x00\x00\x18ftyp"), head)
st, head, body = raw_get("/api/media?k=channels&p=..%2F..&v=full")
check("视频号路径不对 404", st == 404, head)

# 视频号页的元宝总结：下载项按「作者全等 + 文案去空白后前 20 个字相等」配上收件箱里元宝的回答，几条都配上取最新的
YBG = "yb-summary"
yb_rec = lambda n, ts, answer, channels: {**mrec(n, ts, chat=("yb@chatroom", "群元宝")),
                                          "yuanbao": {"url": "https://yb.tencent.com/wx/ct/f/T%d" % n, "answer": answer, "channels": channels}}
yb_ch = lambda author, desc: {"export_id": "export/x", "author": author, "description": desc, "duration": 9, "cover_url": ""}
YB_DESC = "讲推理芯片的新进展与成本拐点，算力需求在涨，国产卡也在追"  # 去空白后前 20 个字：讲推理芯片的新进展与成本拐点，算力需求在
app.inbox.add(YBG, [
    yb_rec(1, 2000, "新要点", [yb_ch("作者甲", "别的视频"), yb_ch("作者乙", "讲推理芯片 的新进展与成本拐点，\n算力需求在 涨了很多")]),
    yb_rec(2, 1000, "旧要点", [yb_ch("作者乙", YB_DESC)]),
    yb_rec(3, 3000, "", [yb_ch("作者乙", YB_DESC)]),  # 最新的一条还没出答案：不算
    yb_rec(4, 1500, "短文案的要点", [yb_ch("作者己", "短文案")]),
    yb_rec(5, 1600, "空文案的要点", [yb_ch("作者戊", "")]),
    yb_rec(6, 1700, "带空格作者的要点", [yb_ch("作者庚 ", YB_DESC)])])
def yb_dl(folder, author, desc, at):
    (app.channels.out_dir / folder).mkdir()
    (app.channels.out_dir / folder / "meta.json").write_text(json.dumps({"id": folder, "author": author, "description": desc, "downloaded_at": at}, ensure_ascii=False), encoding="utf-8")
yb_dl("match", "作者乙", YB_DESC, 10)  # 配上，两条答案里取新的（文案在后面 20 字之外不一样、有空白也配得上）
yb_dl("other-author", "作者丙", YB_DESC, 9)
yb_dl("other-desc", "作者乙", "完全不同的一条视频文案，开头就不一样", 8)
yb_dl("short", "作者己", "短文案", 7)  # 文案不到 20 个字：整段相等就配
yb_dl("prefix-19", "作者乙", YB_DESC[:19], 6)  # 只有前 19 个字：前缀不是同一个 20 字，不配
yb_dl("empty-desc", "作者戊", "", 5)  # 文案空：前缀是空的，不配
yb_dl("blank-desc", "作者戊", " \n\u3000 ", 4)  # 只有空白：去掉后也是空的，不配
yb_dl("author-space", "作者庚", YB_DESC, 3)  # 作者要全等，多一个空格就不是
yb_dl("no-answer-at-all", "作者辛", "没有任何回答", 2)
real_answers, answer_calls = app.inbox.yuanbao_answers, []
app.inbox.yuanbao_answers = lambda *a, **kw: answer_calls.append(1) or real_answers(*a, **kw)
s, d = http("GET", "/api/channels")
summary_of = {x["folder"]: x["summary"] for x in d.get("items", [])}
check("视频号页：下载项带总结，作者全等 + 文案前 20 个字相等才配，几条取最新的",
      s == 200 and summary_of == {"match": "新要点", "other-author": "", "other-desc": "", "short": "短文案的要点", "prefix-19": "", "empty-desc": "",
                                  "blank-desc": "", "author-space": "", "no-answer-at-all": ""}, (s, summary_of))
check("视频号页：每个下载项都有 summary 字符串，一次请求只算一遍回答", all(isinstance(x.get("summary"), str) for x in d["items"]) and len(answer_calls) == 1, (answer_calls, d["items"][:1]))
def db_locked(*a, **kw):
    raise sqlite3.OperationalError("database is locked")
app.inbox.yuanbao_answers = db_locked
s, d = http("GET", "/api/channels")
check("视频号页：收件箱读不出来时总结都是空串，照常返回 200", s == 200 and len(d["items"]) == 9 and all(x["summary"] == "" for x in d["items"]), (s, d.get("items", [])[:1]))
app.inbox.yuanbao_answers = real_answers
s, d = http("GET", "/api/channels")
check("收件箱恢复后总结回来", {x["folder"]: x["summary"] for x in d["items"]}["match"] == "新要点", d["items"][0])
app.inbox.forget_group(YBG)
st, head, body = raw_get("/api/media?k=img&p=attach/../../x&v=thumb")
check("media 越界路径 404", st == 404, st)
st, head, body = raw_get("/api/media?k=evil&p=x")
check("media 未知类型 404", st == 404, st)
vrel = quote("video/2026-11/" + VID_MD5)
st, head, body = raw_get("/api/media?k=video&p=%s&v=thumb" % vrel)
check("media 视频缩略图", st == 200 and body == pic, head)
st, head, body = raw_get("/api/media?k=video&p=%s&v=full" % vrel, "Range: bytes=4-11\r\n")
check("media 视频 Range 206", st == 206 and body == b"ftypmp42" and "bytes 4-11/1002" in head and "Accept-Ranges" in head, head)
st, head, body = raw_get("/api/media?k=video&p=%s&v=full" % vrel, "Range: bytes=-2\r\n")
check("media 视频后缀 Range", st == 206 and len(body) == 2 and "bytes 1000-1001/1002" in head, head)
st, head, body = raw_get("/api/media?k=video&p=%s&v=full" % vrel, "Range: bytes=5000-\r\n")
check("media Range 越界 416", st == 416, head)
st, head, body = raw_get("/api/media?k=video&p=%s&v=full" % vrel)
check("media 视频整段 200", st == 200 and len(body) == 1002, head)
st, head, body = raw_get("/api/media?k=sticker&p=" + tok)
check("media 表情经后端代取", st == 200 and body == gif and "image/gif" in head, head)
wm.fetch = saved_fetch
st, head, body = raw_get("/api/media?k=file&p=" + quote(ftok))
check("media 文件当附件下载", st == 200 and body == b"%PDF-1.7 fake" and "application/octet-stream" in head
      and "attachment; filename*=UTF-8''Q3%20%E8%B4%A2%E6%8A%A5.pdf" in head, head)
st, head, body = raw_get("/api/media?k=file&p=" + quote("2026-12/" + wm._b64("../../x")))
check("media 篡改的文件标记 404", st == 404, st)
# 语音：假的虚拟环境，python 换成脚本，按 server_id 模拟成功 / 没有 / 没装解码库
fv = tmpdir() / "venv"
(fv / "bin").mkdir(parents=True)
(fv / "pyvenv.cfg").write_text("")
(fv / "bin" / "wechat-cli").write_text("")
(fv / "bin" / "python").write_text("#!/bin/sh\n# $1 是 wechat_cli_plus.py\n"
                                   "case \"$3\" in 42) printf 'RIFF0123WAVEdata' ;; 44) exit 4 ;; *) exit 3 ;; esac\n")
os.chmod(fv / "bin" / "python", 0o755)
check("没有 silk 目录时语音未就绪", not pipeline.voice_ready(str(fv / "bin" / "wechat-cli")), None)
(fv / "lib" / "python3.15" / "site-packages" / "pysilk").mkdir(parents=True)
check("装了 silk-python 后语音就绪", pipeline.voice_ready(str(fv / "bin" / "wechat-cli")), None)
os.environ["WECHAT_CLI_BIN"] = str(fv / "bin" / "wechat-cli")
st, head, body = raw_get("/api/media?k=voice&p=42", "Range: bytes=4-7\r\n")
check("media 语音 WAV + Range", st == 206 and body == b"0123" and "audio/wav" in head and "bytes 4-7/16" in head, head)
st, head, body = raw_get("/api/media?k=voice&p=44")
check("没装解码库给出提示", st == 404 and "install.sh" in body.decode(), body)
st, head, body = raw_get("/api/media?k=voice&p=43")
check("本机没有这条语音 404", st == 404, st)
st, head, body = raw_get("/api/media?k=voice&p=1;rm")
check("server_id 不是数字直接拒", st == 404, st)
os.environ["WECHAT_CLI_BIN"] = STUB
wm.msg_dir, wm.load_key = saved
s, d = http("POST", "/api/monitor-start", {}, csrf=TOKEN)
check("monitor-start 全部组开始（菜单栏 app 用）", s == 200 and d["running"] and all(g["running"] for g in d["groups"]), d)
s, d = http("POST", "/api/monitor-stop", {}, csrf=TOKEN)
check("monitor-stop 全部暂停", s == 200 and not any(g["running"] for g in d["groups"]), d)
s, d = http("POST", "/api/group-delete", {"id": GID}, csrf=TOKEN)
check("group-delete", s == 200 and d["groups"] == [], d)
s, d = http("POST", "/api/monitor-start", {}, csrf=TOKEN)
check("没有组时 monitor-start 说清楚", s == 400 and "监控组" in d["error"], (s, d))
s, d = http("POST", "/api/nope", {}, csrf=TOKEN)
check("未知 action 404", s == 404, (s, d))
server.server_close()

# 端口被占（旧控制台没停）时要说清楚，不能报成笼统的「读取本地文件、钥匙串或连接关口失败」
busy = socket.socket()
busy.bind(("127.0.0.1", 0))
busy.listen()
out = subprocess.run([sys.executable, str(Path(PROJ) / "wechat-cli-upload"), "web", "--port", str(busy.getsockname()[1])],
                     capture_output=True, text=True, timeout=30, cwd=PROJ,
                     env={**os.environ, "XDG_CONFIG_HOME": str(tmpdir()), "HOME": str(tmpdir())})  # 配置和家目录都指到临时目录：别碰真实的收件箱、存档、「下载」
busy.close()
check("端口被占用时提示先停旧控制台", out.returncode == 1 and "已被占用" in out.stderr and "Ctrl+C" in out.stderr, out.stderr)

# ---------- 页面资源：import 的每个模块都登记在 ASSETS、文件在 web/ 里（漏一个整页就白屏） ----------
import posixpath, re as _re
WEB = Path(PROJ) / "web"
IMPORT_RE = _re.compile(r"""(?:\bfrom|\bimport)\s*\(?\s*["'](\.{1,2}/[^"']+)["']""")  # from "./x.js"、import "./x.js"、import("./x.js")
pages = [("/app.js", WEB / "app.js")] + [("/js/" + f.name, f) for f in sorted((WEB / "js").glob("*.js"))]
wanted, missing = [], []
for url, f in pages:
    for spec in IMPORT_RE.findall(f.read_text(encoding="utf-8")):
        target = posixpath.normpath(posixpath.join(posixpath.dirname(url), spec))
        wanted.append((url, target))
        if target not in web.ASSETS or not (WEB / web.ASSETS[target][0]).is_file():
            missing.append((url, target))
check("web/app.js 和 web/js/*.js 里 import 的每个模块都登记在 ASSETS、文件存在", len(wanted) >= 10 and not missing, (len(wanted), missing))
check("web/js/ 里每个模块都登记在 ASSETS，ASSETS 里登记的文件都在", all("/js/" + f.name in web.ASSETS for f in (WEB / "js").glob("*.js"))
      and all((WEB / name).is_file() for name, _ in web.ASSETS.values()), [k for k, (n, _) in web.ASSETS.items() if not (WEB / n).is_file()])

# ---------- 链接导出：进群前一节 ----------
md = tmpdir() / "before.md"
md.write_text("# 某人 12-11 转发的链接\n\n> 说明\n\n## 2026-12\n\n- 12-11 23:18 · [文章甲](<https://mp.weixin.qq.com/s/a>)\n"
              "- 12-11 23:19 · [文章乙](<https://mp.weixin.qq.com/s/b>)\n不是链接的行\n", encoding="utf-8")
before = wechat_links.before_lines(md)
check("--before 只取链接行、原样保留", before == ["- 12-11 23:18 · [文章甲](<https://mp.weixin.qq.com/s/a>)",
                                          "- 12-11 23:19 · [文章乙](<https://mp.weixin.qq.com/s/b>)"], before)
out = wechat_links.render("群A", [("2026-12-12 09:00", "张三", "文章丙", "https://mp.weixin.qq.com/s/c")], before)
lines = out.split("\n")
check("进群前一节排在最前、计数写进摘要", "另有进群前 2 条" in lines[2] and lines.index("## 进群前") < lines.index("## 2026-12")
      and lines.index(before[1]) < lines.index("## 2026-12"), out)
check("没有 --before 时不出现进群前", "进群前" not in wechat_links.render("群A", []), None)
# 脚本：--before 给一次就存进设置目录，下次不给也带上；设置目录指到临时目录，不碰真的 .local
home = tmpdir()
env = {**os.environ, "HOME": str(home), "XDG_CONFIG_HOME": str(home / "cfg")}
(home / "Desktop").mkdir()
run = lambda *a: subprocess.run([sys.executable, str(HERE.parent / "scripts" / "export_links.py"), "群C", *a],
                                capture_output=True, text=True, env=env, timeout=60)
set_state({"sessions": [], "history": {"群C": {"messages": LINKS_C}}})
first, second = run("--before", str(md)), run()
store = home / "cfg" / "wechat-cli-upload" / "links-before" / "群C.md"
outs = sorted((home / "Desktop").glob("群C-链接-*.md"))
check("脚本：--before 存起来、下次自动带上", first.returncode == 0 and second.returncode == 0 and store.is_file()
      and oct(store.stat().st_mode & 0o777) == "0o600" and "另有进群前 2 条" in second.stdout
      and len(outs) == 1 and "## 进群前" in outs[0].read_text(), (first.stdout + first.stderr, second.stdout))

# ---------- 探针：解释没找到的媒体 ----------
import contextlib, io
sys.path.insert(0, str(HERE.parent / "scripts"))
import media_probe
acct = tmpdir()
miss_ts = int(time.mktime((2026, 12, 5, 12, 0, 0, 0, 0, -1)))
thumb = acct / "cache" / "2026-12" / "Message" / ("c" * 32) / "Thumb"
thumb.mkdir(parents=True)
(thumb / ("77_%d_thumb.jpg" % miss_ts)).write_bytes(b"x")
img_dir = acct / "msg" / "attach" / ("c" * 32) / "2026-12" / "Img"
img_dir.mkdir(parents=True)
(img_dir / ("0" * 15 + "77" + "0" * 15 + "_t.dat")).write_bytes(b"x")  # md5 里碰巧有 77，不算对上
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    media_probe.explain_misses([{"kind": "img", "chat": "c" * 32, "ts": miss_ts, "local_id": 77, "server_id": 5, "md5s": ["e" * 32]},
                                {"kind": "video", "chat": "d" * 32, "ts": miss_ts, "local_id": 78, "server_id": None, "md5s": []}], str(acct))
out = buf.getvalue()
check("探针：说出没找到的文件名形状和对上的编号", "<n>_<n>_thumb.jpg × 1" in out and "图片 的 local_id 在 cache/<月>/Message/<会话>/Thumb × 1" in out
      and "图片 的 create_time" in out and "哪儿都对不上: 视频 × 1" in out and str(miss_ts) not in out
      and "<md5>_t.dat × 1" in out and "local_id 在 msg/attach" not in out, out)

# 从子进程 stderr 收 MEDIA_MISS 这一段要真的走一遍（曾经因为闭包里 += 报 UnboundLocalError）
proj = tmpdir()
(proj / ".venv" / "bin").mkdir(parents=True)
(proj / ".venv" / "bin" / "python").write_text("")
miss = {"kind": "img", "chat": "c" * 32, "ts": miss_ts, "local_id": 77, "server_id": 5, "md5s": []}
def fake_run(args, **kw):
    if "sessions" in args:
        return subprocess.CompletedProcess(args, 0, '[{"chat": "群A"}]', "")
    return subprocess.CompletedProcess(args, 0, '{"messages": []}', 'MEDIA_STATS {"img:没找到": 1}\nMEDIA_MISS ' + json.dumps([miss]))
saved = media_probe.PROJ, media_probe.subprocess.run
media_probe.PROJ, media_probe.subprocess.run = proj, fake_run
buf = io.StringIO()
try:
    with contextlib.redirect_stdout(buf):
        media_probe.match_messages(str(acct))
    out = buf.getvalue()
except Exception as e:
    out = repr(e)
finally:
    media_probe.PROJ, media_probe.subprocess.run = saved
check("探针：从子进程收到没找到的条目并解释", "没找到文件的: 图片 5 条" in out and "图片 的 local_id 在" in out, out)

print("FAILS:", fails)
sys.exit(1 if fails else 0)
