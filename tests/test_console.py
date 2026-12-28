"""wechat 监控转发控制台单测：pipeline / destinations / monitor / HTTP handler。不碰真实微信。

用法：python3 tests/test_console.py（用同目录的 stub-wechat-cli 假装微信数据）
"""
import hashlib, hmac, json, os, socket, sqlite3, sys, threading, time
from pathlib import Path
from checks import tmpdir  # 临时目录都建在本次运行的总目录下，进程退出时整个删掉（$TMPDIR 也指过去了）

HERE = Path(__file__).resolve().parent
PROJ, STUB = str(HERE.parent), str(HERE / "stub-wechat-cli")
STATE = str(tmpdir() / "stub-state.json")
sys.path.insert(0, PROJ)
os.environ["WECHAT_CLI_BIN"] = STUB
os.environ["STUB_STATE"] = STATE
# 家目录、配置目录指到临时目录：来源 id 读 ~/.wechat-cli/config.json，别碰真实数据（要在导入模块之前设）
FAKE_HOME = tmpdir()
os.environ.update({"HOME": str(FAKE_HOME), "XDG_CONFIG_HOME": str(FAKE_HOME / ".config")})
os.environ.pop("WEEXPORTER_APP", None)  # 发行版靠它认出自己（pipeline.bundled、设置向导的 translocated）：从 app 里跑测试也按开发版算

import wechat_pipeline as pipeline
import wechat_destinations as dest
import wechat_monitor as monitor
import wechat_sources
import weexporter_web as web
import wechat_records as wr
wr.ARCHIVE_DIR, wr.EXPORT_DIR = tmpdir() / "微信消息", tmpdir()  # 不碰真的「下载」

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
check("query_args 也收控制台换好的本机时间（YYYY-MM-DD HH:MM:SS），别的写法照样拒",
      pipeline.query_args("2026-11-30 10:00:00", "2026-12-05 09:59:59") == ["--start-time", "2026-11-30 10:00:00", "--end-time", "2026-12-05 09:59:59"]
      and all(_raises(lambda v=v: pipeline.query_args(start=v), ValueError) for v in ("2026-12-01 10:00", "2026-12-01T10:00:00", "2026-12-01 10:00:00 ")), None)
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

# 真包集成：项目 .venv 在时，验证替换确实接进了上游的格式化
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
    # 老的工作副本、运行副本里可能还躺着根目录的旧 wechat_cli.py：plus 得先把自己的目录挤出导入路径，才导得到上游包
    stale = tmpdir()
    (stale / "wechat_cli_plus.py").write_bytes((Path(PROJ) / "wechat_cli_plus.py").read_bytes())
    (stale / "wechat_cli.py").write_text('raise SystemExit("stale shadow")\n')
    r = subprocess.run([str(vpy), str(stale / "wechat_cli_plus.py"), "--help"], capture_output=True, text=True, cwd="/", timeout=60,
                       env={**os.environ, "PYTHONPATH": PROJ, "HOME": str(tmpdir()), "XDG_CONFIG_HOME": str(tmpdir())})
    check("根目录残留旧 wechat_cli.py 时 plus 仍导到上游包", r.returncode == 0 and "stale shadow" not in r.stdout + r.stderr, r.stdout + r.stderr)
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
# 避免真实 keychain / 网络：推送都经 _post 发出去，换成假的，记下发了什么；fail_post 里放一个异常就抛它
dest.gateway.keychain_token = lambda gw, token=None: "T" * 40
dest.gateway.upload_token = lambda gw: "T" * 40
dest._weimporter_token = lambda base, token=None: "W" * 40
posted, fail_post = [], []
def fake_post(url, data, headers):
    posted.append({"url": url, "headers": {k.lower(): v for k, v in headers.items()}, "body": data})
    if fail_post:
        raise fail_post[0]
    return {}
dest._post = fake_post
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
check("旧的直接投递（deliver_to）没了：监控、手动发送都走发件流", not hasattr(store, "deliver_to"), None)

# 前哨的口令在钥匙串里读不到（security 命令失败，CalledProcessError）：「发测试」记成一次失败，不往外抛——
# 抛出去 HTTP 连接就断了，页面什么都收不到；提示是中文，不带命令输出
import subprocess
real_upload_token = dest.gateway.upload_token
def no_token(gw):
    raise subprocess.CalledProcessError(44, ["/usr/bin/security", "find-generic-password", "-w"], stderr="SECRET-keychain-output")
dest.gateway.upload_token = no_token
try:
    try:
        lost_test = store.test(r3["id"])
    except Exception as e:
        lost_test = repr(e)
finally:
    dest.gateway.upload_token = real_upload_token
check("前哨口令读不到：「发测试」记成失败（ok=False、中文提示、不带命令输出），不抛；最近一次记进目的地的状态", isinstance(lost_test, dict)
      and lost_test["ok"] is False and "令牌" in lost_test["detail"] and "SECRET" not in lost_test["detail"] and "CalledProcessError" not in lost_test["detail"]
      and next(d for d in store.public() if d["id"] == r3["id"])["last"]["ok"] is False, lost_test)
posted.clear()
tq = store.test(r3["id"])
check("「发测试」前哨：上传一个测试链接批（前哨也走 _post：有总时限、回执最多 1 MB）", tq["ok"] is True and posted
      and posted[-1]["url"] == "https://ingest.example.org/v1/wechat/batches" and json.loads(posted[-1]["body"])["urls"] == ["https://mp.weixin.qq.com/s/TESTtest123"], (tq, posted))

posted.clear()
store.delete(r2["id"])
check("delete 生效", len(store.public()) == 2, store.public())
tr = store.test(A)
body_t = json.loads(posted[-1]["body"]) if posted else {}
check("test webhook 成功：发一个测试信封（kind=test），带 bearer 和可校验的签名", tr["ok"] and posted and posted[-1]["url"] == "https://bot.example/hook"
      and body_t.get("kind") == "test" and body_t.get("schema") == "wechat-message/1" and len(body_t.get("records", [])) == 1
      and posted[-1]["headers"].get("authorization") == "Bearer THEIR"
      and posted[-1]["headers"].get("x-wechat-signature") == "sha256=" + hmac.new(A_SECRET.encode(), posted[-1]["body"], hashlib.sha256).hexdigest(), (tr, posted))

# ---------- monitor（监控组） ----------
P = wechat_sources.passes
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
    """目的地表 + 发件流的替身。get 给目的地配置；enqueue 记下每次放进发件流的 ((目的地,), 正文)，fail 时抛 sqlite3.OperationalError
    （发件流写不进去：游标不动，下一轮重来）；返回一个批次号，record_ids 给回这批的记录 id（监控据此在收件箱记「排队中」）。"""
    def __init__(self): self.calls = []; self.fail = False; self.batches = {}
    def public(self): return [{"id": "d1"}, {"id": "d2"}]
    def get(self, i):
        if i not in ("d1", "d2"):
            raise dest.DestinationError("没有这个目的地")
        return {"id": i, "name": "目的地" + i, "type": "webhook", "content": "records"}
    def enqueue(self, d, group, records, kind, source_id, now):
        self.calls.append(((d["id"],), [r["text"] for r in records]))
        if self.fail:
            raise sqlite3.OperationalError("database is locked")
        bid = "b%d" % len(self.batches)
        self.batches[bid] = [r["id"] for r in records]
        return [bid]
    def record_ids(self, bid, dest_id): return self.batches[bid]
    def run_log(self, *a, **kw): pass

class FakeArchive:
    def __init__(self): self.added = []
    def add(self, records): self.added += [(r["id"], r["monitor"]["name"]) for r in records]
archives = {}

rec = RecordingStore()
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": 1000}],
           "history": {"群A": {"username": "a@chatroom", "messages": []}}})
m = monitor.Monitor(STUB, rec, tmpdir() / "monitor-state.json", archive_for=lambda g: archives.setdefault(g["name"], FakeArchive()), outbox=rec)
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
                     inbox=inbox, settings=wechat_settings.Settings(settings_file), outbox=rec2)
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
check("放进发件流的记进收件箱：排队中", [(d["id"], d["state"]) for d in items(g2["id"])[0]["deliveries"]] == [("d2", "queued")]
      and all([(d["id"], d["state"]) for d in x["deliveries"]] == [("d1", "queued")] for x in items(g3["id"])), items(g3["id"])[0]["deliveries"])
check("没目的地的组不记投递", all(x["deliveries"] == [] for x in items(g4["id"])), items(g4["id"]))
check("JSONL 照存", [i for i, _ in archives2["全收"].added] == ["b@chatroom:%d" % n for n in range(1, 6)], archives2)

# 一轮里发件流写不进去：记一条 error 事件、游标不动；下轮重来，放进去了收件箱记排队中
s0 = inbox.events_after(None)["seq"]
rec2.fail = True
HIST["b@chatroom"].append(rec_of("b@chatroom", 6, "李四", "会失败的", 20))
feed(HIST)
tick(mi)
evs = inbox.events_after(s0)["events"]
check("发件流写不进去：一轮只记一条 error 事件（带组名、目的地）", [e["kind"] for e in evs] == ["message", "error"] and evs[1]["group_id"] == g3["id"]
      and "全收" in evs[1]["text"] and "目的地d1" in evs[1]["text"], evs)
check("发件流写不进去：这条还没有投递记录", items(g3["id"])[0]["deliveries"] == [], items(g3["id"])[0]["deliveries"])
rec2.fail = False
tick(mi)
check("下轮放进去了：收件箱记排队中，已经提醒过的不再记事件", [(d["id"], d["state"]) for d in items(g3["id"])[0]["deliveries"]] == [("d1", "queued")]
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
check("收件箱写不进去，JSON 照存，活动里说明是监控记录", ("b@chatroom:9", "全收") in archives2["全收"].added
      and any(a["kind"] == "error" and "监控记录" in a["detail"] for a in mi.activity), mi.activity[-3:])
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
check("收件箱忘不掉，组照样删掉、活动里记一条", mf.groups() == [] and any(a["kind"] == "error" and "监控记录" in a["detail"] for a in mf.activity), mf.activity)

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
mx = monitor.Monitor(STUB, rec3, env / "iso-state.json", archive_for=archive3_for, inbox=inbox, settings=wechat_settings.Settings(settings_file), outbox=rec3)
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
check("重来放进发件流后收件箱记排队中", [(d["id"], d["state"]) for d in items(gd["id"])[0]["deliveries"]] == [("d1", "queued")], items(gd["id"])[0]["deliveries"])

# 发件流一直写不进去：同一组 10 分钟内只记一次 error 事件（和哪个目的地无关），隔够 10 分钟再记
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
check("一直失败：10 分钟内每组只记一条 error 事件（每轮都重来）", len(errors_of(gf["id"])) == 1 and len(errors_of(gg["id"])) == 1
      and sum(1 for c in rec3.calls if c[1] == ["发不出去"]) >= 6, (inbox.events_after(s0)["events"], len(rec3.calls)))
tick(mx, B + 601)
check("隔够 10 分钟再记一条", len(errors_of(gf["id"])) == 2 and len(errors_of(gg["id"])) == 2, inbox.events_after(s0)["events"])
mx.save_group({**gf, "destinations": ["d1"]})
tick(mx, B + 631)
check("换了目的地还是同一个错（发件流写不进去和目的地无关）：10 分钟内不再记", len(errors_of(gf["id"])) == 2 and len(errors_of(gg["id"])) == 2,
      [(e["group_id"], e["text"]) for e in inbox.events_after(s0)["events"] if e["kind"] == "error"])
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
asked_x = lambda: sum(1 for l in argv_log.read_text().splitlines() if json.loads(l)[:2] == ["history", "x@chatroom"])  # 监控按 username 问上游
mx.last_run.clear()
mx._tick(B + 1100)
check("一个组读历史出错：同一轮后面的组照样发、照样提醒", rec3.calls[-1] == (("d2",), ["照常"])
      and [e["text"] for e in inbox.events_after(s0)["events"] if e["group_id"] == gy["id"]] == ["群Y · 周九：照常"], (rec3.calls[-2:], inbox.events_after(s0)["events"]))
errs = [(e["group_id"], e["text"]) for e in inbox.events_after(s0)["events"] if e["kind"] == "error"]
check("出错的组记 error 事件（带组名），活动里也记", len(errs) == 2 and errs[0][0] == gx["id"] and errs[0][1].startswith("会出错的 · ") and "x@chatroom" in errs[0][1]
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
day = wr.taipei_day(ts)  # 按天文件按台北的日子（这台机器不一定在 +08:00）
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

# ---------- 设置向导：控制台里的 Setup 换成假微信（不碰真的微信、~/.wechat-cli、osascript，不联网） ----------
import wechat_setup, wechat_wxapp

SETUP_FORBIDDEN = []  # 假的管理员脚本、提取密钥一旦被调到就记在这里：这些测试一次都不该走到


def setup_forbidden(*args, **kwargs):
    SETUP_FORBIDDEN.append(args)
    raise AssertionError("设置向导的测试不该走到管理员脚本")


class SetupWx:
    """wechat_wxapp 的替身（同名函数，和 tests/test_setup.py 里的 FakeWx 一样）：微信装好了、也重签了、在运行、有写入。"""

    def __init__(self):
        self.calls, self.open_error = [], None
        self.latest = {"version": "4.2.1", "url": "https://dldir1v6.qq.com/weixin/Universal/Mac/WeChatMac_4.2.1.dmg", "size": 3}

    def files_dir(self):
        d = FAKE_HOME / "xwechat_files"
        d.mkdir(exist_ok=True)
        return d

    def installed(self, app=None):
        return {"version": "4.2.1", "bundle_id": wechat_wxapp.BUNDLE_ID}

    def signature(self, app=None, run=None):
        return {"team": None, "adhoc": True, "task_allow": True}

    def older(self, installed, latest):
        return wechat_wxapp.older(installed, latest)

    def official_latest(self, fetch=None):
        return dict(self.latest)

    def running_pid(self, run=None):
        return 4242

    def started_at(self, pid, run=None, now=None):
        return 100.0

    def current_account(self):
        return FAKE_HOME / "xwechat_files" / "wxid_abc"

    def written_since(self, account, ts):
        return True

    def open_wechat(self, run=None):
        self.calls.append("open_wechat")
        if self.open_error:
            raise self.open_error

    def open_pane(self, which, run=None):
        self.calls.append("open_pane:" + which)


class SetupSessions:
    """假的 pipeline.list_sessions。hold 是个 Event 时，下一次调用停在那儿等它放行（只拦一次），entered 记「已经停在里面了」。"""

    def __init__(self):
        self.hold, self.entered, self.calls = None, threading.Event(), []

    def __call__(self, wechat_cli, limit=50):
        self.calls.append((wechat_cli, limit))
        hold, self.hold = self.hold, None
        if hold is not None:
            self.entered.set()
            hold.wait(5)
        return [{"username": "wxid_abc"}]


def setup_release(reply):
    """假的 app 新版本查询：fetch(url) -> dict。"""
    return lambda url: dict(reply)


class FakeSetup(wechat_setup.Setup):
    """App 里 Setup(folder, cli_bin) 的替身：还是这个类，wx / sessions / fetch 换成假的；start() 只记次数，不起刷新线程。"""
    RELEASE = {"tag_name": "v1.1.0", "html_url": "https://github.com/Ray-hola/WeExporter/releases/tag/v1.1.0"}

    def __init__(self, folder, cli_bin):
        self.fake_wx, self.fake_sessions, self.started = SetupWx(), SetupSessions(), 0
        super().__init__(folder, cli_bin, wx=self.fake_wx, privileged=setup_forbidden, init=setup_forbidden,
                         sessions=self.fake_sessions, fetch=setup_release(self.RELEASE))

    def start(self, every=300):
        self.started += 1


web.Setup = FakeSetup  # 要在第一次 make_server 之前换：App 建 Setup 时就用这个

# ---------- HTTP handler (socketpair) ----------
cfg = tmpdir() / "config.json"
ARCHIVE_T, CHANNELS_T = tmpdir() / "微信消息", tmpdir() / "视频号"  # 设置里的存放位置指到临时目录，不碰真的「下载」
cfg.with_name("settings.json").write_text(json.dumps({"archive_dir": str(ARCHIVE_T), "channels_dir": str(CHANNELS_T)}))
server, app = web.make_server(cfg, 0)
Handler = server.RequestHandlerClass
PORT = server.server_port
check("启动：发件流在 config 同级（600），发送线程与自更新线程起来了，拉取口默认关着", app.outbox.path == cfg.with_name("outbox.db")
      and oct(app.outbox.path.stat().st_mode & 0o777) == "0o600" and app.outbox_error == ""
      and app.sender._thread is not None and app.sender._thread.is_alive()
      and app.updater._loop_thread is not None and app.updater._loop_thread.is_alive() and app.feed is None, app.outbox_error)
check("启动：监控、回填用同一个来源和同一个发件流", app.monitor.source is app.source is app.backfill.source and app.monitor.outbox is app.outbox is app.backfill.outbox
      and app.sender.outbox is app.outbox, None)
app.sender.stop()  # 下面要发的都手动 send_now / step，不让后台线程插进来
app.updater.stop()  # 自更新定时检查也先停下，保持各阶段缓存状态确定
# 监控线程 group-run 开始时才起来、之后一直醒着：每 5 秒醒一次，第一次醒来就按保留期（默认 30 天）清收件箱，下面的测试消息时间戳是 1970 年的，
# 一清就没了——清在哪一步看测试跑得多快（机器忙时撞进写入收件箱之后，KeyError 或「清理跑了两次」），所以让它醒了什么都不做；要清理、要轮询都手动调
# （轮询和每日核查由本文件前面单独建的 Monitor 实例，以及 tests/test_monitor.py 测，不靠这个共用的监控线程）
app.monitor._step = lambda now=None: None

def _serve_once(handler_cls, sock, srv):
    try:
        handler_cls(sock, ("test", 0), srv)
    finally:
        sock.close()

CONSOLE_KEY = getattr(server, "console_key", "")  # 控制台钥匙：下面的请求默认都带（X-Console-Key）


def http(method, path, body=None, csrf=None, origin=True, host=True, key=True, extra=""):
    a, b = socket.socketpair()
    t = threading.Thread(target=_serve_once, args=(Handler, b, server)); t.start()
    data = json.dumps(body).encode() if body is not None else b""
    head = "%s %s HTTP/1.1\r\n" % (method, path)
    head += "Host: %s\r\n" % ("127.0.0.1:%d" % PORT if host else "evil.example")
    if key:
        head += "X-Console-Key: %s\r\n" % (CONSOLE_KEY if key is True else key)
    head += extra
    head += "Content-Length: %d\r\n" % len(data)
    head += "Content-Type: application/json\r\n"
    if origin:
        head += "Origin: http://127.0.0.1:%d\r\n" % PORT
    if csrf:
        head += "X-Console-Token: %s\r\n" % csrf
    a.sendall(head.encode() + b"\r\n" + data)
    raw = b""
    while chunk := a.recv(65536):
        raw += chunk
    a.close()
    t.join()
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
IDLE_APP = {
    "version": "1.0.0", "latest": None, "url": None,
    "bundled": False, "can_update": False, "updated_from": None,
    "update": {"state": "idle", "checked_at": None, "size": None, "notes": "", "progress": None, "error": "", "error_action": ""},
}
check("首轮现查前 /api/state：setup.done 是 None（未知）、app 只看缓存不联网",
      d["setup"].get("done") is None and d["setup"].get("attention") is False
      and d.get("app") == IDLE_APP, (d.get("setup"), d.get("app")))
s, d = http("GET", "/api/state", host=False)
check("错误 Host 403", s == 403, (s, d))

# ---------- 控制台钥匙：每个请求（页面、接口、媒体）都要带，菜单栏 app 用请求头，窗口里的页面用 cookie ----------
def raw(method, path, extra="", key=False):
    """发一个请求，返回 (状态, 头文本, 体字节)。默认不带钥匙。"""
    a, b = socket.socketpair()
    t = threading.Thread(target=_serve_once, args=(Handler, b, server)); t.start()
    if key:
        extra = "X-Console-Key: %s\r\n" % (CONSOLE_KEY if key is True else key) + extra
    a.sendall(("%s %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Length: 0\r\n%s\r\n" % (method, path, PORT, extra)).encode())
    got = b""
    while chunk := a.recv(65536):
        got += chunk
    a.close()
    t.join()
    head, body = got.split(b"\r\n\r\n", 1)
    return int(head.split(b" ", 2)[1]), head.decode("latin-1"), body


check("钥匙：make_server 起的控制台有一把 32 字符以上的钥匙", len(CONSOLE_KEY) >= 32, len(CONSOLE_KEY))
st_k, d_k = http("GET", "/api/state", key=False)
check("钥匙：没带 → /api/state 401，回 JSON 说从菜单栏打开", st_k == 401 and "菜单栏" in d_k.get("error", "") and "csrf" not in d_k, (st_k, d_k))
st_k, d_k = http("GET", "/api/state", key="x" * 43)
check("钥匙：带错 → 401", st_k == 401 and "csrf" not in d_k, (st_k, d_k))
st_k, d_k = http("GET", "/api/state", key=False, extra="Cookie: a=1; wxk_%d=%s; b=2\r\n" % (PORT, CONSOLE_KEY))
check("钥匙：cookie wxk_<端口> 带对 → 200（和别的 cookie 混在一起也认）", st_k == 200 and d_k.get("csrf") == TOKEN, st_k)
st_k, d_k = http("GET", "/api/state", key=False, extra="Cookie: wxk_%d=%s\r\n" % (PORT + 1, CONSOLE_KEY))
check("钥匙：别的端口的 cookie 不算 → 401", st_k == 401, st_k)
st_k, d_k = http("GET", "/api/state")
check("钥匙：请求头 X-Console-Key 带对 → 200", st_k == 200 and d_k.get("csrf") == TOKEN, st_k)
for api_path in ("/api/sessions", "/api/messages?chat=x", "/api/media?k=img", "/api/avatar?u=x", "/api/events", "/api/nope"):
    st_k, h_k, b_k = raw("GET", api_path)
    check("钥匙：没带 → %s 401 JSON" % api_path, st_k == 401 and "application/json" in h_k and "菜单栏" in json.loads(b_k)["error"], (st_k, b_k[:80]))
st_k, h_k, b_k = raw("GET", "/")
check("钥匙：没带 → 页面 / 401，是一页说从菜单栏打开的 HTML", st_k == 401 and "text/html" in h_k and "菜单栏" in b_k.decode(), (st_k, h_k))
st_k, h_k, b_k = raw("GET", "/app.js")
check("钥匙：没带 → 脚本也 401", st_k == 401, st_k)
st_k, h_k, b_k = raw("GET", "/?key=" + CONSOLE_KEY)
check("钥匙：/?key=对的 → 303 回 /，种上 HttpOnly、SameSite=Strict 的 wxk_<端口> cookie",
      st_k == 303 and "\r\nLocation: /\r\n" in h_k
      and ("\r\nSet-Cookie: wxk_%d=%s; Path=/; HttpOnly; SameSite=Strict\r\n" % (PORT, CONSOLE_KEY)) in h_k
      and CONSOLE_KEY not in b_k.decode(), h_k)
st_k, h_k, b_k = raw("GET", "/?key=" + "y" * 43)
check("钥匙：/?key=错的 → 401，不种 cookie", st_k == 401 and "Set-Cookie" not in h_k, h_k)
st_k, h_k, b_k = raw("GET", "/?key=" + CONSOLE_KEY + "&key=" + "y" * 43)
check("钥匙：/?key= 给了两个 → 401（只认一个）", st_k == 401 and "Set-Cookie" not in h_k, h_k)
st_k, d_k = http("POST", "/api/monitor-stop", {}, csrf=TOKEN, key=False)
check("钥匙：POST 带了令牌和 Origin、没带钥匙 → 401", st_k == 401, (st_k, d_k))
st_k, d_k = http("GET", "/api/state", host=False, key=False)
check("钥匙：Host 不对先拦（403）", st_k == 403, st_k)

# console_key()：环境变量 > 存着的钥匙文件 > 新建一把（0600，目录 0700）
kd = tmpdir() / "Application Support" / "WeExporter"
kf = kd / "console.key"
k1 = web.console_key(kf)
check("console_key：没有文件 → 新建一把存下（文件 600、目录 700），再取还是它",
      len(k1) >= 32 and kf.read_text().strip() == k1 and oct(kf.stat().st_mode & 0o777) == "0o600"
      and oct(kd.stat().st_mode & 0o777) == "0o700" and web.console_key(kf) == k1, k1)
kf.write_text("short\n")
k2 = web.console_key(kf)
check("console_key：文件里不是一把像样的钥匙 → 换一把新的存下", len(k2) >= 32 and k2 != "short" and kf.read_text().strip() == k2, k2)
os.environ["WEEXPORTER_CONSOLE_KEY"] = "E" * 40
k3 = web.console_key(kf)
check("console_key：菜单栏 app 用环境变量传来的优先，用完从环境里拿掉（子进程拿不到）",
      k3 == "E" * 40 and "WEEXPORTER_CONSOLE_KEY" not in os.environ and kf.read_text().strip() == k2, k3)
os.environ["WEEXPORTER_CONSOLE_KEY"] = "bad key"
k4 = web.console_key(kf)
check("console_key：环境变量里的不像样 → 不用，也拿掉，照旧用文件里的", k4 == k2 and "WEEXPORTER_CONSOLE_KEY" not in os.environ, k4)
kdir = tmpdir() / "is-a-dir"
kdir.mkdir()
k5 = web.console_key(kdir)
check("console_key：文件读不了（是个目录）→ 不出错，这次用一把临时的", len(k5) >= 32 and kdir.is_dir(), k5)
check("console_key：默认放在 ~/Library/Application Support/WeExporter/console.key（假 HOME 下）",
      web.console_key_file() == FAKE_HOME / "Library" / "Application Support" / "WeExporter" / "console.key", web.console_key_file())
check("控制台横幅：终端里带钥匙的地址，进日志（不是终端）时不带钥匙",
      web.banner(8765, "K" * 40, True) == "本机控制台 http://127.0.0.1:8765/?key=" + "K" * 40
      and "K" * 40 not in web.banner(8765, "K" * 40, False) and "http://127.0.0.1:8765" in web.banner(8765, "K" * 40, False), None)

# ---------- 设置向导：/api/setup*、/api/state 里的 setup 和 app ----------
SETUP_KEYS = {"key", "title", "state", "summary", "cause", "next", "action", "action_label", "blocked_by", "run_id"}
SETUP_RUN_KEYS = {"run_id", "step", "action", "state", "started", "ended", "code", "progress", "cause", "next", "tail"}
NEWER = {
    "version": "1.0.0", "latest": "1.1.0", "url": "https://github.com/Ray-hola/WeExporter/releases/tag/v1.1.0",
    "bundled": False, "can_update": False, "updated_from": None,
    "update": {"state": "available", "checked_at": None, "size": None, "notes": "", "progress": None, "error": "", "error_action": ""},
}


def setup_wait(timeout=5):
    """等后台那次运行跑完。"""
    end = time.monotonic() + timeout
    while app.setup.current() is not None and time.monotonic() < end:
        time.sleep(0.01)
    return app.setup.current() is None


check("App.setup 是 Setup(config 同级目录, cli_bin)，起来时 start() 只调了一次（刷新线程）",
      isinstance(app.setup, wechat_setup.Setup) and app.setup.folder == cfg.parent and app.setup.cli_bin is web.cli_bin
      and app.setup.started == 1, (app.setup.folder, app.setup.started))
s, d = http("GET", "/api/setup")
sv_steps = d.get("steps") or []
check("GET /api/setup 200：七步、按顺序、每步的键齐全", s == 200 and [x["key"] for x in sv_steps] == list(wechat_setup.STEPS)
      and all(set(x) == SETUP_KEYS for x in sv_steps), (s, d))
check("GET /api/setup：run 没有在跑的是 null，done、attention、translocated 是布尔", s == 200 and d["run"] is None
      and all(isinstance(d[k], bool) for k in ("done", "attention", "translocated")) and d["translocated"] is False, d)
check("GET /api/setup：app 带版本号、有新版本时带 latest 和链接；wechat 是微信的版本、官网版本、签名",
      d.get("app") == NEWER and d.get("wechat") == {"version": "4.2.1", "official": {"version": "4.2.1", "size": 3}, "signature": "adhoc+task_allow"},
      (d.get("app"), d.get("wechat")))
check("GET /api/setup：顶层只有约定的几个键", set(d) == {"steps", "run", "done", "attention", "translocated", "app", "wechat"}, sorted(d))
check("GET /api/setup、/api/setup-report 别的 Host 403", http("GET", "/api/setup", host=False)[0] == 403
      and http("GET", "/api/setup-report", host=False)[0] == 403
      and http("GET", "/api/setup-log?run=x", host=False)[0] == 403, None)

# 在 /api/state 里：setup.state 照旧，多 done、attention（和 translocated）；顶层多 app
s, d = http("GET", "/api/state")
check("/api/state：setup.state 照旧，多了 done、attention（布尔）", s == 200 and {"state", "wechat_running", "wechat_cli", "cards"} <= set(d["setup"])
      and isinstance(d["setup"]["done"], bool) and isinstance(d["setup"]["attention"], bool) and d["setup"]["translocated"] is False, d.get("setup"))
check("/api/state：顶层 app 带 version、latest、url", d.get("app") == NEWER, d.get("app"))
real_update = app.setup.app_update
app.setup.app_update = lambda cached_only=False: None  # 没有新版本
s, d = http("GET", "/api/state")
app.setup.app_update = real_update
check("/api/state：没有新版本时 app 是 {version, latest: null, url: null, ...}", s == 200 and d.get("app") == IDLE_APP, d.get("app"))
def update_unwritable(cached_only=False):
    raise OSError("状态文件写不进去")
app.setup.app_update = update_unwritable  # 查到了新版本但存不进状态文件
s, d = http("GET", "/api/state")
s2, d2 = http("GET", "/api/setup")
app.setup.app_update = real_update
check("app 新版本存不进状态文件（OSError）：/api/state、/api/setup 照常返回，只是没有 latest", s == 200 and d.get("app") == IDLE_APP
      and s2 == 200 and d2["app"]["latest"] is None and len(d2["steps"]) == 7, (s, d.get("app"), s2))
os.environ["WEEXPORTER_APP"] = "/private/var/folders/x/AppTranslocation/y/d/WeExporter.app"  # 从「下载」里直接打开的 app（被 macOS 挪到随机位置）
s, d = http("GET", "/api/state")
s2, d2 = http("GET", "/api/setup")
os.environ.pop("WEEXPORTER_APP")
check("app 被 macOS 挪了位置（AppTranslocation）：state.setup 和 /api/setup 都说 translocated，且 can_update 为 False",
      s == 200 and d["setup"]["translocated"] is True and d["app"]["bundled"] is True and d["app"]["can_update"] is False
      and s2 == 200 and d2["translocated"] is True, (d.get("setup"), d.get("app"), d2.get("translocated")))

# 不带令牌、操作不对、参数不对
s, d = http("POST", "/api/setup-run", {"step": "read", "action": "check"})
check("setup-run 没有令牌 403", s == 403, (s, d))
s, d = http("POST", "/api/setup-run", {"step": "nope", "action": "x"}, csrf=TOKEN)
check("setup-run 没有这一步 400，带原因", s == 400 and d.get("error") == "没有这个操作", (s, d))
check("setup-run 步骤和动作对不上、参数不是字符串 400", all(http("POST", "/api/setup-run", body, csrf=TOKEN)[0] == 400 for body in (
    {"step": "read", "action": "extract"}, {"step": "disk", "action": "check"}, {"step": 1, "action": "check"}, {"step": "read"},
    {"action": "check"}, {"step": ["read"], "action": ["check"]}, {"step": "read", "action": None})), None)
check("没有任何一次运行被误起", app.setup.current() is None and not app.setup._state["runs"], app.setup._state["runs"])

# 即时动作：open
s, d = http("POST", "/api/setup-run", {"step": "disk", "action": "open"}, csrf=TOKEN)
s2, d2 = http("POST", "/api/setup-run", {"step": "appmgmt", "action": "open"}, csrf=TOKEN)
s3, d3 = http("POST", "/api/setup-run", {"step": "login", "action": "open"}, csrf=TOKEN)
check("setup-run open：打开系统设置那一页、打开微信，回 {}，不记运行", (s, d, s2, d2, s3, d3) == (200, {}, 200, {}, 200, {}) and
      app.setup.fake_wx.calls == ["open_pane:disk", "open_pane:appmgmt", "open_wechat"] and not app.setup._state["runs"],
      (s, d, s2, d2, s3, d3, app.setup.fake_wx.calls))
check("setup-run open 只认 disk、appmgmt、login，别的一步 400", all(http("POST", "/api/setup-run", {"step": k, "action": "open"}, csrf=TOKEN)[0] == 400
      for k in ("wechat", "sign", "keys", "read", "nope")), None)
app.setup.fake_wx.open_error = OSError("打开微信失败（The application cannot be found）")
s, d = http("POST", "/api/setup-run", {"step": "login", "action": "open"}, csrf=TOKEN)
app.setup.fake_wx.open_error = None
check("setup-run open 打不开：400，带上「打开微信失败…」的原因（不是笼统的「操作失败」）", s == 400 and d == {"error": "打开微信失败（The application cannot be found）"}, (s, d))

# 运行：一次一个
sv_gate = threading.Event()
app.setup.fake_sessions.hold = sv_gate
app.setup.fake_sessions.entered.clear()
s, d = http("POST", "/api/setup-run", {"step": "read", "action": "check"}, csrf=TOKEN)
SV_RUN = d.get("run_id")
check("setup-run read/check 200 带 run_id（后台去跑，不等跑完）", s == 200 and set(d) == {"run_id"} and isinstance(SV_RUN, str)
      and app.setup.fake_sessions.entered.wait(5), (s, d))
s, d = http("POST", "/api/setup-run", {"step": "read", "action": "check"}, csrf=TOKEN)
check("上一步还在跑：再发一次 409，带「已经有一步在运行」", s == 409 and d == {"error": wechat_setup.BUSY}, (s, d))
s, d = http("POST", "/api/setup-run", {"step": "nope", "action": "x"}, csrf=TOKEN)
check("上一步还在跑时，不认得的请求还是 400（409 只给合法的请求）", s == 400, (s, d))
s, d = http("GET", "/api/setup")
sv_run = d.get("run") or {}
check("运行中的 /api/setup：run 是那次运行（running），读到消息那步也是 running 并带 run_id", s == 200 and set(sv_run) == SETUP_RUN_KEYS
      and sv_run["run_id"] == SV_RUN and sv_run["state"] == "running" and {x["key"]: x for x in d["steps"]}["read"]["state"] == "running"
      and {x["key"]: x for x in d["steps"]}["read"]["run_id"] == SV_RUN, d.get("run"))
sv_gate.set()
check("放行后这次运行跑完", setup_wait())
s, d = http("GET", "/api/setup")
sv_read = {x["key"]: x for x in d["steps"]}["read"]
check("跑完后 /api/setup：run 回到 null；读到消息那步不再是 running，run_id 还指着这次", s == 200 and d["run"] is None
      and sv_read["state"] != "running" and sv_read["run_id"] == SV_RUN, (d.get("run"), sv_read))

# 日志
s, d = http("GET", "/api/setup-log?run=" + SV_RUN)
check("setup-log 200 带 text：开头、读到会话列表、结尾的退出码", s == 200 and set(d) == {"text"} and d["text"].startswith("开始 ")
      and "步骤 读到消息 · 再读一次" in d["text"] and "读到会话列表" in d["text"] and "退出码 0" in d["text"], (s, d))
SV_NO_RUN = {"error": "没有这次运行的记录"}
sv_got = {q: http("GET", "/api/setup-log" + q) for q in ("?run=../../etc/passwd", "?run=..%2F..%2Fetc%2Fpasswd", "?run=20990101-000000-read",
                                                       "?run=", "", "?other=" + SV_RUN, "?run=" + SV_RUN + "/../" + SV_RUN)}
check("setup-log 没有这次运行 / 路径穿越 / 没给 run：404 {error: 没有这次运行的记录}", all(v == (404, SV_NO_RUN) for v in sv_got.values()), sv_got)

# 诊断报告：整份去敏，假 HOME 的路径一个都不能有
sv_cli = FAKE_HOME / ".venv" / "bin" / "wechat-cli"
os.environ["WECHAT_CLI_BIN"] = str(sv_cli)  # 日志里「命令 …」会带上这个路径：报告和日志都得把主目录换成 ~
s, d = http("POST", "/api/setup-run", {"step": "read", "action": "check"}, csrf=TOKEN)
SV_RUN2 = d.get("run_id")
setup_wait()
os.environ["WECHAT_CLI_BIN"] = STUB
sv_log = app.setup._log_path(SV_RUN2).read_text(encoding="utf-8") if SV_RUN2 else ""
check("（前提）这次运行的日志文件里真的写了假 HOME 的路径", str(FAKE_HOME) in sv_log, sv_log)
s, d = http("GET", "/api/setup-report")
sv_text = d.get("text", "")
check("setup-report 200 带 text：有报告内容，没有假 HOME 的路径（原样的、realpath 的都不能有），主目录换成了 ~",
      s == 200 and set(d) == {"text"} and sv_text.startswith("微信监控转发 诊断报告") and "【日志】" in sv_text
      and str(FAKE_HOME) not in sv_text and os.path.realpath(FAKE_HOME) not in sv_text and "~/.venv/bin/wechat-cli" in sv_text, (s, sv_text[:300]))
s, d = http("GET", "/api/setup-log?run=" + SV_RUN2)
check("setup-log 里的主目录也换成了 ~", s == 200 and str(FAKE_HOME) not in d["text"] and "~/.venv/bin/wechat-cli" in d["text"], d)

# init 不再有：提取密钥走 setup-run
s, d = http("POST", "/api/init", {}, csrf=TOKEN)
check("POST /api/init 404（提取密钥改走 setup-run）", s == 404 and d == {"error": "操作不存在。"}, (s, d))
check("POST_ACTIONS：去掉 init，加了 setup-run；ASSETS 登记了 /js/setup.js", "init" not in web.POST_ACTIONS and "setup-run" in web.POST_ACTIONS
      and web.ASSETS.get("/js/setup.js") == ("js/setup.js", "text/javascript"), None)
check("设置向导的这些请求没有走到管理员脚本、没有联网（假的 privileged / init 一次都没被调）", SETUP_FORBIDDEN == [], SETUP_FORBIDDEN)

s, d = http("GET", "/api/sessions")
check("sessions 列出并标记 watched", s == 200 and len(d["sessions"]) == 2 and d["sessions"][0]["watched"] is False, d)
check("会话列表的时间按台北（按 timestamp 换，不用上游按本机时区写的）", d["sessions"][0]["time"] == _dt.fromtimestamp(1000, wr.TAIPEI).strftime("%m-%d %H:%M")
      and d["sessions"][1]["time"] == _dt.fromtimestamp(500, wr.TAIPEI).strftime("%m-%d %H:%M"), d["sessions"])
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
check("settings-save 回应多带一项 feed_state（拉取口实际的状态，同 /api/state.feed）：关着", d2.get("feed_state") == {"on": False, "address": "127.0.0.1:8766", "running": False, "error": ""},
      d2.get("feed_state"))
no_fs = lambda x: {k: v for k, v in x.items() if k != "feed_state"}  # 设置本身（回应里去掉 feed_state）
check("settings-save 文件权限 600、位置建好", oct(cfg.with_name("settings.json").stat().st_mode & 0o777) == "0o600"
      and NEW_ARCHIVE.is_dir() and NEW_CHANNELS.is_dir(), None)
s, d3 = http("GET", "/api/state")
check("保存后 state、监控组文件夹、视频号下载位置都跟着换", d3["settings"] == no_fs(d2) and d3["archive_dir"] == str(NEW_ARCHIVE)
      and app.monitor.archive_for({"name": "情报", "id": "x"}).root == NEW_ARCHIVE / "情报" and app.channels.out_dir == NEW_CHANNELS,
      (d3.get("archive_dir"), app.channels.out_dir))
s, d3 = http("POST", "/api/settings-save", {**d2, "poll_sec": 7}, csrf=TOKEN)
check("settings-save 不合法 400，点名刷新间隔", s == 400 and "刷新间隔" in d3["error"], (s, d3))
s, d3 = http("GET", "/api/settings")
check("不合法的保存没改动设置", d3 == no_fs(d2), d3)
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
# 查询历史（会话页读 GET /api/messages，下面还有它的几条）：120 条消息，按 50 条一页往前翻
many = ["[2026-12-01 %02d:%02d] 张三: 第%d条%s" % (8 + i // 60, i % 60, i, " 关键" if i % 40 == 0 else "") for i in range(120)]
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": 1000}],
           "history": {"群A": {"messages": many}, "群B": {"messages": ["[2026-12-01 07:00] 李四: 关键在这"]}}})
taipei_70 = _dt.fromtimestamp(monitor.line_time(many[70][1:17]), wr.TAIPEI).strftime("%Y-%m-%d %H:%M")
s, d = http("POST", "/api/history", {"chat": "群A"}, csrf=TOKEN)
check("POST /api/history 没有了（会话页改读 GET /api/messages）：404 操作不存在", s == 404 and d == {"error": "操作不存在。"}
      and "history" not in web.POST_ACTIONS, (s, d))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4A&offset=100")
check("/api/messages 翻到底 has_more=False", s == 200 and d["count"] == 20 and d["messages"][0]["text"].startswith("第0条")
      and not d["has_more"], (s, d.get("count")))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4A&start=2026-12-01&end=2026-12-02&type=text")
argv = Path(STATE + ".argv").read_text().splitlines()[-1]
check("/api/messages 透传起止日期和类型", s == 200 and "--start-time" in argv and "--end-time" in argv and '"--type", "text"' in argv, argv)
s, d = http("GET", "/api/messages?chat=%E7%BE%A4A&keyword=%E5%85%B3%E9%94%AE")
check("/api/messages 关键词限定会话", s == 200 and d["count"] == 3 and all(m["chat"]["name"] == "群A" for m in d["messages"]), d)
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": 1000},
                        {"chat": "brandsessionholder", "username": "brandsessionholder", "timestamp": 999},
                        {"chat": "@opencustomerservicemsg", "username": "@opencustomerservicemsg", "timestamp": 998},
                        {"chat": "旧公众号", "username": "gh_old", "timestamp": 1}],
           "history": {"群A": {"messages": many}, "群B": {"messages": ["[2026-12-01 07:00] 李四: 关键在这"]}, "旧公众号": {"empty": True}}})
s, d = http("GET", "/api/sessions")
check("会话列表不列文件夹入口（订阅号消息等）", s == 200 and [x["username"] for x in d["sessions"]] == ["a@chatroom", "gh_old"], d)
s, d = http("GET", "/api/messages?chat=%E6%97%A7%E5%85%AC%E4%BC%97%E5%8F%B7")
check("/api/messages：一条消息都没存的会话显示为空（会话页写「没有聊天记录」），不报错", s == 200 and d["messages"] == [] and d["title"] == "旧公众号"
      and not d["has_more"], (s, d))
s, d = http("GET", "/api/messages?chat=%E4%B8%8D%E5%AD%98%E5%9C%A8%E7%9A%84%E7%BE%A4")
check("/api/messages：真找不到的会话照常报错", s == 502 and "找不到聊天对象" in d.get("error", ""), (s, d))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4A&type=evil")
check("/api/messages 非法类型 400", s == 400, (s, d))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4A&keyword=--limit")
check("/api/messages 关键词以 - 开头 400", s == 400, (s, d))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4A&offset=-1")
check("/api/messages 负 offset 400", s == 400, (s, d))
s, d = http("POST", "/api/export", {"chat": "群A", "format": "txt"}, csrf=TOKEN)
check("导出 txt 全量", s == 200 and d["count"] == 120 and d["filename"].endswith(".txt") and d["content"].count("\n[2026-12-01") == 120
      and not d["truncated"], (s, d.get("count")))
check("导出 txt：每行时间按台北，文件名里的日期按台北", "\n[%s] 张三: 第70条" % taipei_70 in d["content"]
      and d["filename"].endswith("-%s.txt" % _dt.now(wr.TAIPEI).strftime("%Y%m%d")), d["filename"])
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
s, d = http("GET", "/api/inbox?view=all&chat=a@chatroom")
s2, d2 = http("GET", "/api/inbox?chat=wxid_z")
s3, d3 = http("GET", "/api/inbox?view=all&chat=nope@chatroom")
s4, d4 = http("GET", "/api/inbox?view=all&group=%s&chat=a@chatroom" % G2)
s5, d5 = http("GET", "/api/inbox?view=all&chat=")
check("/api/inbox?chat= 只看这个会话（可以和 group、view 一起用）；没有的会话是空的；chat 为空 = 不筛",
      s == 200 and [x["id"] for x in d["items"]] == ["a@chatroom:%d" % n for n in range(7, 0, -1)] and d["unread"] == {"all": 8, GID: 7, G2: 2, G3: 0}
      and s2 == 200 and [x["id"] for x in d2["items"]] == ["wxid_z:8"] and s3 == 200 and d3["items"] == [] and not d3["has_more"]
      and s4 == 200 and [x["id"] for x in d4["items"]] == ["a@chatroom:1"] and s5 == 200 and len(d5["items"]) == 8, (d, d2, d3, d4, len(d5["items"])))
s, d = http("GET", "/api/inbox-chats")
brief = lambda c: (c["id"], c["name"], c["kind"], c["timestamp"], c["unread"], c["groups"], c["last"]["id"])
chats_all = [("wxid_z", "张三", "group", 8000, 1, [G2], "wxid_z:8"), ("a@chatroom", "群A", "group", 7000, 7, [GID, G2], "a@chatroom:7")]
check("/api/inbox-chats 按会话汇总：新的在前，名字、类别、时间、未读数、所属组、最新一条；带各组未读数",
      s == 200 and [brief(c) for c in d["chats"]] == chats_all and d["unread"] == {"all": 8, GID: 7, G2: 2, G3: 0}
      and d["chats"][1]["last"]["deliveries"] == [] and d["chats"][1]["last"]["read"] is False, (s, d))
s2, d2 = http("GET", "/api/inbox-chats?group=" + G2)
s3, d3 = http("GET", "/api/inbox-chats?group=" + GID)
s4, d4 = http("GET", "/api/inbox-chats?group=" + G3)
s5, d5 = http("GET", "/api/inbox-chats?group=")
check("/api/inbox-chats?group= 只列有消息在这个组的会话（未读数、最新一条只算这个组的）；空组是空的；group 为空 = 全部",
      s2 == 200 and [brief(c) for c in d2["chats"]] == [("wxid_z", "张三", "group", 8000, 1, [G2], "wxid_z:8"), ("a@chatroom", "群A", "group", 1000, 1, [GID, G2], "a@chatroom:1")]
      and s3 == 200 and [brief(c) for c in d3["chats"]] == [("a@chatroom", "群A", "group", 7000, 7, [GID, G2], "a@chatroom:7")]
      and s4 == 200 and d4["chats"] == [] and d4["unread"] == d["unread"] and s5 == 200 and [brief(c) for c in d5["chats"]] == chats_all, (d2, d3, d4))
s2, d2 = http("GET", "/api/inbox-chats?unread=1")
s3, d3 = http("GET", "/api/inbox-chats?unread=0&x=1&limit=zz")
check("/api/inbox-chats 带 unread=1（全是未读时同没带）；别的值和不认识的参数照常", s2 == 200 and [brief(c) for c in d2["chats"]] == chats_all
      and s3 == 200 and [brief(c) for c in d3["chats"]] == chats_all, (d2, d3))
check("/api/inbox-chats 别的 Host 403", http("GET", "/api/inbox-chats", host=False)[0] == 403, None)
s, d = http("GET", "/api/state")
check("/api/state 带总未读数", s == 200 and d.get("unread") == 8, d.get("unread"))
check("/api/state 带整数 inbox_rev（收件箱收进新消息的计数）", s == 200 and type(d.get("inbox_rev")) is int and d["inbox_rev"] == app.inbox.rev >= 2, (d.get("inbox_rev"), app.inbox.rev))
s, d = http("GET", "/api/inbox-groups")
mons = [g["id"] for g in app.monitor.groups()]
got = {g["id"]: (g["last"] and g["last"]["id"], g["unread"]) for g in d.get("groups", [])}
check("/api/inbox-groups：groups 和监控组一一对上、顺序同监控组（没收过消息的空组也在），last 是该组最新一条（没有是 null），unread 是该组未读数",
      s == 200 and [g["id"] for g in d["groups"]] == mons and {GID, G2, G3} <= set(mons)
      and got[GID] == ("a@chatroom:7", 7) and got[G2] == ("wxid_z:8", 2) and got[G3] == (None, 0), (s, mons, got))
check("/api/inbox-groups：「全部」的最新一条和未读数；各组未读数 unread 同 /api/inbox-chats；last 同形（带所属组、投递）",
      d["all"]["last"]["id"] == "wxid_z:8" and d["all"]["unread"] == 8 and d["unread"] == http("GET", "/api/inbox-chats")[1]["unread"] == {"all": 8, GID: 7, G2: 2, G3: 0}
      and d["groups"][mons.index(GID)]["last"] == http("GET", "/api/inbox-chats?group=" + GID)[1]["chats"][0]["last"]
      and d["groups"][mons.index(G2)]["last"]["groups"] == [G2] and d["groups"][mons.index(G2)]["last"]["deliveries"] == [], (d["all"], d["unread"]))
check("/api/inbox-groups 别的 Host 403", http("GET", "/api/inbox-groups", host=False)[0] == 403, None)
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
saved_checked = app.setup._checked
app.setup._checked = None
try:
    s_u, d_u = http("GET", "/api/state")
finally:
    app.setup._checked = saved_checked
pipeline.setup_status = real_setup
app.inbox.unread_total = real_unread
check("/api/state 回退分支（微信读不了）里收件箱出错也只是 0", s == 200 and d.get("unread") == 0 and "读取微信数据失败" in d.get("error", ""), (s, d))
check("/api/state 回退分支（微信读不了）也带 done（未现查前 None、现查后布尔）、attention 和 app：页面靠 setup.done 决定要不要进向导",
      s == 200 and d["setup"]["state"] == "error"
      and isinstance(d["setup"].get("done"), bool) and isinstance(d["setup"].get("attention"), bool) and d.get("app") == NEWER
      and s_u == 200 and d_u["setup"]["state"] == "error" and d_u["setup"].get("done") is None and d_u["setup"].get("attention") is False,
      (s, d.get("setup"), d.get("app"), d_u.get("setup")))
s, d = http("GET", "/api/state")
check("收件箱恢复后未读数照旧", d.get("unread") == 8, d.get("unread"))

s, d = http("POST", "/api/inbox-star", {"id": "a@chatroom:2", "on": True}, csrf=TOKEN)
s2, d2 = http("GET", "/api/inbox?view=starred")
check("inbox-star 收藏后星标视图里有", s == 200 and d == {"ok": True} and [x["id"] for x in d2["items"]] == ["a@chatroom:2"]
      and d2["items"][0]["starred"] is True, (s, d, d2))
s, d = http("POST", "/api/inbox-star", {"id": "a@chatroom:2", "on": False}, csrf=TOKEN)
check("inbox-star 取消收藏", s == 200 and http("GET", "/api/inbox?view=starred")[1]["items"] == [], (s, d))
s, d = http("POST", "/api/inbox-star", {"id": "没有这条", "on": True}, csrf=TOKEN)
check("inbox-star 不存在的 id 400", s == 400 and "不在监控记录" in d["error"], (s, d))
check("inbox-star 缺 id、on 不是布尔值 400，没令牌 403", http("POST", "/api/inbox-star", {"on": True}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-star", {"id": "a@chatroom:2", "on": "yes"}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-star", {"id": "a@chatroom:2", "on": True})[0] == 403, None)

# 手动发送：放进这个目的地的发件流（kind=manual，组 manual），发送线程当场发（send_now），返回 {ok, detail, name}
posted.clear(); fail_post.clear()
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:2", "dest": BOT}, csrf=TOKEN)
body = json.loads(posted[-1]["body"]) if posted else {}
check("inbox-send 成功：当场推给这一个目的地，返回 ok、detail、name", s == 200 and d == {"ok": True, "detail": "已发出 1 条", "name": "bot"}
      and len(posted) == 1 and posted[0]["url"] == "https://b.example/h", (s, d, posted))
check("inbox-send 推的是信封：kind=manual、组 manual、本机来源，记录不带控制台取文件的地址", body.get("kind") == "manual"
      and body.get("group", {}).get("id") == "manual" and body.get("source_id") == app.source.source_id == "wechat-local"
      and [r["id"] for r in body.get("records", [])] == ["a@chatroom:2"] and body["records"][0]["media"] == {"kind": "image", "available": True}, body)
s, d = http("GET", "/api/inbox?view=all")
sent_to = {x["id"]: x["deliveries"] for x in d["items"]}["a@chatroom:2"]
check("inbox-send 成功的结果记进这条的投递（「全部」里看得到，已发）", len(sent_to) == 1 and sent_to[0]["id"] == BOT and sent_to[0]["ok"]
      and sent_to[0]["state"] == "sent" and sent_to[0]["detail"] == "已发出 1 条" and sent_to[0]["name"] == "bot", sent_to)
in_group = lambda n=2: {x["id"]: x["deliveries"] for x in http("GET", "/api/inbox?view=all&group=" + GID)[1]["items"]}["a@chatroom:%d" % n]
check("inbox-send 的结果在这条所在的组视图里也看得到", [(x["id"], x["state"]) for x in in_group()] == [(BOT, "sent")], in_group())
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:2", "dest": BOT}, csrf=TOKEN)
check("inbox-send 同一条再发：不重复发，200 {ok: true, detail: 已经发过了}", s == 200 and d == {"ok": True, "detail": "已经发过了", "name": "bot"}
      and len(posted) == 1, (s, d, len(posted)))
check("inbox-send 记在组 manual 下", [r[0] for r in sqlite3.connect(app.inbox.path).execute(
      "SELECT DISTINCT group_id FROM deliveries WHERE msg_id = 'a@chatroom:2'")] == ["manual"], None)
# 连不上：按退避排队（不算请求出错），ok=false 带原因；再点一次当场重发，不等退避
fail_post.append(dest.URLError("refused"))
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:3", "dest": BOT}, csrf=TOKEN)
fail_post.clear()
check("inbox-send 连不上：200，ok 为 false 并带原因（稍后自动重试）", s == 200 and d["ok"] is False and d["detail"].startswith("连接失败") and "重试" in d["detail"]
      and d["name"] == "bot", (s, d))
check("……收件箱里这条是排队中", [(x["id"], x["state"]) for x in in_group(3)] == [(BOT, "queued")], in_group(3))
s, d = http("GET", "/api/outbox")
check("/api/outbox：每个目的地一个键，排队数、搁置的、最近一次发出（台北时间）", s == 200 and set(d) == {x["id"] for x in app.destinations.public()}
      and d[BOT]["queued"] == 1 and d[BOT]["parked"] == [] and isinstance(d[BOT]["last_sent"], str) and len(d[BOT]["last_sent"]) == 19, d)
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:3", "dest": BOT}, csrf=TOKEN)
check("inbox-send 再点一次：当场重发（不等退避），发出、收件箱已发，只发这一批", s == 200 and d == {"ok": True, "detail": "已发出 1 条", "name": "bot"}
      and len(posted) == 3 and [(x["id"], x["state"]) for x in in_group(3)] == [(BOT, "sent")]
      and http("GET", "/api/outbox")[1][BOT]["queued"] == 0, (s, d, len(posted), in_group(3)))
# 对方不收（令牌不对）：搁置；「设置 → 目的地」里重试（收件箱又显示排队中，发送线程发出）或丢弃
fail_post.append(dest.HTTPError("https://b.example/h", 401, "no", {}, None))
s4, d4 = http("POST", "/api/inbox-send", {"id": "a@chatroom:4", "dest": BOT}, csrf=TOKEN)
s5, d5 = http("POST", "/api/inbox-send", {"id": "a@chatroom:5", "dest": BOT}, csrf=TOKEN)
fail_post.clear()
check("inbox-send 对方不收：200，ok=false、原因「令牌不对」，收件箱记失败", s4 == 200 and d4 == {"ok": False, "detail": "令牌不对", "name": "bot"}
      and [(x["id"], x["state"], x["detail"]) for x in in_group(4)] == [(BOT, "failed", "令牌不对")], (s4, d4, in_group(4)))
s, d = http("GET", "/api/outbox")
parked = d[BOT]["parked"]
check("/api/outbox：搁置的批次带 batch_id、条数、原因、建批时间（Unix 秒）", s == 200 and len(parked) == 2 and parked[0]["count"] == 1
      and parked[0]["reason"] == "令牌不对" and isinstance(parked[0]["created"], (int, float)) and len(parked[0]["batch_id"]) == 64, d)
P4, P5 = parked[0]["batch_id"], parked[1]["batch_id"]
check("inbox-send 搁置了的再点：不重发，说清楚在哪里重试", http("POST", "/api/inbox-send", {"id": "a@chatroom:4", "dest": BOT}, csrf=TOKEN)[1]["ok"] is False
      and len(posted) == 5, len(posted))
bad_retry = {"没有这个目的地": {"dest": "gone", "batch": P4}, "没有这一批": {"dest": BOT, "batch": "f" * 64}, "缺 batch": {"dest": BOT},
             "batch 不是字符串": {"dest": BOT, "batch": 5}, "dest 不是字符串": {"dest": None, "batch": P4}}
for act in ("outbox-retry", "outbox-discard"):
    got = {k: http("POST", "/api/" + act, v, csrf=TOKEN) for k, v in bad_retry.items()}
    check(act + "：目的地、批次不对 400", all(x[0] == 400 and x[1].get("error") for x in got.values()), got)
    check(act + "：没令牌 403", http("POST", "/api/" + act, {"dest": BOT, "batch": P4})[0] == 403, None)
s, d = http("POST", "/api/outbox-retry", {"dest": BOT, "batch": P4}, csrf=TOKEN)
check("outbox-retry：搁置的放回发件流，收件箱又显示排队中", s == 200 and d == {"ok": True} and http("GET", "/api/outbox")[1][BOT]["queued"] == 1
      and [p["batch_id"] for p in http("GET", "/api/outbox")[1][BOT]["parked"]] == [P5]
      and [(x["id"], x["state"]) for x in in_group(4)] == [(BOT, "queued")], (s, d, in_group(4)))
check("outbox-retry 同一批再重试：已经不在搁置里了，400", http("POST", "/api/outbox-retry", {"dest": BOT, "batch": P4}, csrf=TOKEN)[0] == 400, None)
app.sender.step(time.time())
check("……发送线程下一轮发出去，收件箱已发", http("GET", "/api/outbox")[1][BOT]["queued"] == 0 and len(posted) == 6
      and [(x["id"], x["state"]) for x in in_group(4)] == [(BOT, "sent")], (len(posted), in_group(4)))
s, d = http("POST", "/api/outbox-discard", {"dest": BOT, "batch": P5}, csrf=TOKEN)
check("outbox-discard：丢掉搁置的批次，不再出现；再丢一次 400", s == 200 and d == {"ok": True} and http("GET", "/api/outbox")[1][BOT]["parked"] == []
      and app.outbox.batch(P5, BOT)["status"] == "discarded" and http("POST", "/api/outbox-discard", {"dest": BOT, "batch": P5}, csrf=TOKEN)[0] == 400, (s, d))
check("……收件箱里这批记「已丢弃」（不再停在搁置的原因上）", [(x["id"], x["state"], x["detail"]) for x in in_group(5)] == [(BOT, "failed", "已丢弃")], in_group(5))
check("inbox-send 丢弃了的再点：不重发", http("POST", "/api/inbox-send", {"id": "a@chatroom:5", "dest": BOT}, csrf=TOKEN)[1]["ok"] is False and len(posted) == 6, len(posted))
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:5", "dest": BOT}, csrf=TOKEN)
check("inbox-send 丢弃过的：说清楚这条不会再发到这个目的地（丢弃 = 不再发到这里，Ruling 11），不提「补发」", s == 200 and d["ok"] is False
      and "不会再发到这个目的地" in d["detail"] and "补发" not in d["detail"] and len(posted) == 6, (s, d))
check("inbox-send 消息或目的地不存在 400，缺字段 400，没令牌 403", http("POST", "/api/inbox-send", {"id": "没有这条", "dest": BOT}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-send", {"id": "a@chatroom:2", "dest": "gone"}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-send", {"id": "a@chatroom:2"}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-send", {"id": "a@chatroom:6", "dest": BOT})[0] == 403 and len(posted) == 6, len(posted))
# 发出去 7 天后批次被清理掉了（items 里还记着入过队）：不知道当时是发出还是丢弃，照实说，不再发
gone_batch = app.outbox.item_batch(BOT, "a@chatroom:2")[1]
with sqlite3.connect(app.outbox.path) as con:
    con.execute("DELETE FROM batches WHERE batch_id = ? AND dest_id = ?", (gone_batch, BOT))
con.close()
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:2", "dest": BOT}, csrf=TOKEN)
check("inbox-send 批次已经清理掉了：不重发，说「之前已经处理过（发出或丢弃）」，不说「已经发过了」", s == 200 and d["ok"] is False
      and d["detail"].startswith("之前已经处理过（发出或丢弃") and "不会再发到这个目的地" in d["detail"] and "已经发过了" not in d["detail"] and len(posted) == 6 and app.outbox.item_batch(BOT, "a@chatroom:2") == (True, gone_batch),
      (s, d, len(posted)))
# 链接型目的地（只发文章链接），这条没有文章链接：登记过、不用发
s, d = http("POST", "/api/destination-add", {"name": "链接钩子", "type": "webhook", "url": "https://lk.example/h", "content": "links"}, csrf=TOKEN)
LK = d.get("id")
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:1", "dest": LK}, csrf=TOKEN)
s2, d2 = http("POST", "/api/inbox-send", {"id": "a@chatroom:1", "dest": LK}, csrf=TOKEN)
check("inbox-send 到链接型目的地、这条没有文章链接：200 {ok, 没有文章链接，不用发}，什么都没推；再点一次也一样", s == 200
      and d == {"ok": True, "detail": "没有文章链接，不用发", "name": "链接钩子"} and d2 == d and len(posted) == 6
      and app.outbox.item_batch(LK, "a@chatroom:1") == (True, None), (s, d, d2, len(posted)))
http("POST", "/api/destination-delete", {"id": LK}, csrf=TOKEN)
real_record = app.inbox.record_delivery
def full_disk(*a, **kw):
    raise sqlite3.OperationalError("database or disk is full")
app.inbox.record_delivery = full_disk
before_n = len(app.monitor.activity)
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:6", "dest": BOT}, csrf=TOKEN)
app.inbox.record_delivery = real_record
notes = [a for a in app.monitor.activity[before_n:] if a["kind"] == "error"]
check("inbox-send 发出去了但结果记不进收件箱：仍是 200 和真实结果，不让用户重发", s == 200 and d == {"ok": True, "detail": "已发出 1 条", "name": "bot"}
      and len(posted) == 7, (s, d, len(posted)))
check("……记一条活动，不带聊天内容；收件箱里没有这条的投递", len(notes) == 1 and "监控记录" in notes[0]["detail"]
      and "群A" not in json.dumps(app.monitor.activity[before_n:], ensure_ascii=False) and "正文" not in json.dumps(app.monitor.activity[before_n:], ensure_ascii=False)
      and in_group(6) == [], (app.monitor.activity[before_n:], in_group(6)))

# 目的地：加 WeImporter（令牌进钥匙串）、拉取口（令牌只给这一次）；「发测试」走推送、不进发件流
s, d = http("POST", "/api/destination-add", {"type": "weimporter", "name": "收端", "url": "https://wi.example.org/", "token": "W" * 40}, csrf=TOKEN)
WIM = d.get("id")
check("destination-add weimporter：只回 id，地址去掉末尾 /", s == 200 and set(d) == {"id"} and app.destinations.get(WIM)["url"] == "https://wi.example.org", (s, d))
s, d = http("POST", "/api/destination-add", {"type": "pull", "name": "服务器来拉"}, csrf=TOKEN)
PULL, PULL_TOKEN = d.get("id"), d.get("token")
check("destination-add pull：回 id、一次性 token、note；destinations.json 里没有明文", s == 200 and set(d) == {"id", "token", "note"} and len(PULL_TOKEN) >= 43
      and PULL_TOKEN not in app.destinations.path.read_text(encoding="utf-8") and "token_sha256" not in json.dumps(http("GET", "/api/destinations")[1]), (s, d))
check("destination-add 类型不对、WeImporter 令牌太短 400", http("POST", "/api/destination-add", {"type": "ftp", "name": "x"}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/destination-add", {"type": "weimporter", "name": "x", "url": "https://w.example", "token": "short"}, csrf=TOKEN)[0] == 400, None)
n_batches = sqlite3.connect(app.outbox.path).execute("SELECT COUNT(*) FROM batches").fetchone()[0]
posted.clear()
s, d = http("POST", "/api/destination-test", {"id": WIM}, csrf=TOKEN)
check("destination-test WeImporter：推一个测试批到 /v1/records/batches，ok", s == 200 and d["ok"] is True and posted
      and posted[-1]["url"] == "https://wi.example.org/v1/records/batches" and posted[-1]["headers"].get("authorization") == "Bearer " + "W" * 40, (s, d, posted))
s, d = http("POST", "/api/destination-test", {"id": BOT}, csrf=TOKEN)
check("destination-test webhook：ok，测试批是信封（kind=test）", s == 200 and d["ok"] is True and json.loads(posted[-1]["body"])["kind"] == "test", (s, d))
fail_post.append(dest.HTTPError("https://b.example/h", 500, "boom", {}, None))
s, d = http("POST", "/api/destination-test", {"id": BOT}, csrf=TOKEN)
fail_post.clear()
check("destination-test 失败：200，ok=false 带原因", s == 200 and d["ok"] is False and "500" in d["detail"], (s, d))
n_posted = len(posted)
s, d = http("POST", "/api/destination-test", {"id": PULL}, csrf=TOKEN)
check("destination-test 拉取口：没有可推的地址，ok=false 说清楚，什么都没发", s == 200 and d["ok"] is False and "拉取" in d["detail"] and len(posted) == n_posted, (s, d))
check("destination-test 不进发件流；没有这个目的地 400", sqlite3.connect(app.outbox.path).execute("SELECT COUNT(*) FROM batches").fetchone()[0] == n_batches
      and http("POST", "/api/destination-test", {"id": "gone"}, csrf=TOKEN)[0] == 400, None)

# 拉取口：手动发到拉取口 = 排进发件流等对方来取；设置里开了就起监听口，令牌取得到批次，确认后收件箱记「已被取走」
s, d = http("POST", "/api/inbox-send", {"id": "a@chatroom:7", "dest": PULL}, csrf=TOKEN)
check("inbox-send 到拉取口：排进发件流等对方来取，ok，收件箱排队中", s == 200 and d["ok"] is True and "取" in d["detail"] and d["name"] == "服务器来拉"
      and [(x["id"], x["state"]) for x in in_group(7)] == [(PULL, "queued")] and http("GET", "/api/outbox")[1][PULL]["queued"] == 1, (s, d, in_group(7)))
s, d = http("GET", "/api/state")
check("/api/state.feed：默认关着，地址是设置里的", d.get("feed") == {"on": False, "address": "127.0.0.1:8766", "running": False, "error": ""}, d.get("feed"))
def free_port():
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        return sk.getsockname()[1]
FEED_PORT = free_port()
s, d = http("POST", "/api/settings-save", {"feed": {"on": True, "host": "127.0.0.1", "port": FEED_PORT}}, csrf=TOKEN)
st = http("GET", "/api/state")[1]
check("settings-save 开拉取口：回完整设置带 feed；state.feed 在运行", s == 200 and d["feed"] == {"on": True, "host": "127.0.0.1", "port": FEED_PORT}
      and http("GET", "/api/settings")[1]["feed"]["on"] is True
      and st["feed"] == {"on": True, "address": "127.0.0.1:%d" % FEED_PORT, "running": True, "error": ""} and app.feed is not None, (s, d, st.get("feed")))
check("settings-save 回应的 feed_state 是保存后拉取口实际的状态（在运行），页面按它说", d.get("feed_state") == st["feed"], (d.get("feed_state"), st.get("feed")))
def feed_call(method, path, token, body=None):
    a, b = socket.socketpair()
    t = threading.Thread(target=_serve_once, args=(app.feed.httpd.RequestHandlerClass, b, app.feed.httpd)); t.start()
    data = json.dumps(body).encode() if body is not None else b""
    a.sendall(("%s %s HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer %s\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n"
               % (method, path, token, len(data))).encode() + data)
    raw = b""
    while chunk := a.recv(65536):
        raw += chunk
    a.close()
    t.join()
    return int(raw.split(b" ", 2)[1]), json.loads(raw.split(b"\r\n\r\n", 1)[1])
s, d = feed_call("GET", "/v1/feed/next?after=0", PULL_TOKEN)
check("拉取口：拉取令牌取得到这个目的地的批次（手动发的那条）", s == 200 and [r["id"] for b in d["batches"] for r in b["records"]] == ["a@chatroom:7"]
      and d["batches"][0]["kind"] == "manual", (s, d))
check("拉取口：控制台令牌、错令牌一律 401", feed_call("GET", "/v1/feed/next", TOKEN)[0] == 401 and feed_call("GET", "/v1/feed/next", PULL_TOKEN + "x")[0] == 401, None)
s, d2 = feed_call("POST", "/v1/feed/ack", PULL_TOKEN, {"through_seq": d["next_after"]})
check("拉取口确认后：收件箱这条记「已被取走」，排队数清零", s == 200 and d2 == {"acked": 1} and [(x["id"], x["state"]) for x in in_group(7)] == [(PULL, "taken")]
      and http("GET", "/api/outbox")[1][PULL]["queued"] == 0 and http("GET", "/api/outbox")[1][PULL]["last_sent"], (s, d2, in_group(7)))
check("拉取口不认控制台的接口", feed_call("GET", "/api/state", PULL_TOKEN)[0] == 404, None)
old_feed, PORT2 = app.feed, free_port()
s, d = http("POST", "/api/settings-save", {"feed": {"on": True, "host": "127.0.0.1", "port": PORT2}}, csrf=TOKEN)
check("改了拉取口端口：旧的停掉、按新端口起", s == 200 and old_feed.httpd is None and app.feed is not old_feed and app.feed.httpd is not None
      and http("GET", "/api/state")[1]["feed"]["address"] == "127.0.0.1:%d" % PORT2, http("GET", "/api/state")[1]["feed"])
s, d = http("POST", "/api/settings-save", {"feed": {"on": True, "host": "127.0.0.1", "port": PORT}}, csrf=TOKEN)
check("拉取口端口和控制台一样：400 点名拉取口，原来的照跑", s == 400 and "拉取口" in d["error"] and app.feed.httpd is not None
      and http("GET", "/api/settings")[1]["feed"]["port"] == PORT2, (s, d))
s, d = http("POST", "/api/settings-save", {"feed": {"on": True, "host": "8.8.8.8", "port": PORT2}}, csrf=TOKEN)
check("拉取口地址不是本机 / 私有网段：400 点名拉取口", s == 400 and "拉取口" in d["error"], (s, d))
busy_feed = socket.socket()
busy_feed.bind(("127.0.0.1", 0)); busy_feed.listen()
BUSY = busy_feed.getsockname()[1]
try:
    s, d = http("POST", "/api/settings-save", {"feed": {"on": True, "host": "127.0.0.1", "port": BUSY}}, csrf=TOKEN)
    st = http("GET", "/api/state")[1]
    last_note = app.monitor.activity[-1]
    app.retry_feed()  # 每分钟一次的重试（FD5）：端口还被占着
    app.retry_feed()
    retried = (app.feed, app.monitor.activity[-1] is last_note, http("GET", "/api/state")[1]["feed"])
finally:
    busy_feed.close()
check("拉取口端口被占：设置照样存下（200），state.feed 没在跑、error 说原因，活动里记一条", s == 200 and d["feed"]["port"] == BUSY
      and st["feed"]["running"] is False and st["feed"]["on"] is True and "占用" in st["feed"]["error"] and app.feed is None
      and any(a["kind"] == "error" and "拉取口" in a["detail"] for a in app.monitor.activity), st.get("feed"))
check("……控制台照常回应", http("GET", "/api/destinations")[0] == 200 and http("GET", "/api/outbox")[0] == 200, None)
check("……settings-save 回应的 feed_state 说没绑上和原因（页面不再说「拉取口开了」）", d.get("feed_state") == st["feed"] and d["feed_state"]["running"] is False
      and "占用" in d["feed_state"]["error"], d.get("feed_state"))
check("拉取口开着但没起来：每分钟再试一次绑定（FEED_RETRY_SEC = 60）；还是起不来：照样没跑、原因照旧，不再重复记活动", web.FEED_RETRY_SEC == 60
      and retried[0] is None and retried[1] is True and retried[2]["running"] is False and "占用" in retried[2]["error"], retried)
app.retry_feed()
st = http("GET", "/api/state")[1]
check("……端口空出来了：再试一次就起来了，state.feed 在运行、没有错", app.feed is not None and app.feed.port == BUSY
      and st["feed"] == {"on": True, "address": "127.0.0.1:%d" % BUSY, "running": True, "error": ""}, st.get("feed"))
check("……关着、或已经在跑的不动（retry_feed 只管开着但没跑的）", (app.retry_feed() or app.feed) is not None and app.feed.port == BUSY, None)
s, d = http("POST", "/api/settings-save", {"feed": {"on": False, "host": "127.0.0.1", "port": 8766}}, csrf=TOKEN)
check("关掉拉取口：不在跑、没有错", s == 200 and app.feed is None and http("GET", "/api/state")[1]["feed"] == {"on": False, "address": "127.0.0.1:8766", "running": False, "error": ""}, None)

# 来源列表
real_keys = pipeline.keys_present
pipeline.keys_present = lambda: True
try:
    s, d = http("GET", "/api/sources")
finally:
    pipeline.keys_present = real_keys
s2, d2 = http("GET", "/api/sources")  # 临时家目录里没有密钥
check("/api/sources：裸数组，现在只有本机微信；有密钥是就绪，没有是要初始化", s == 200 and d == [{"id": "wechat-local", "name": "本机微信", "state": "ready", "detail": ""}]
      and s2 == 200 and len(d2) == 1 and d2[0]["state"] == "needs_init" and d2[0]["detail"], (s, d, s2, d2))
check("/api/sources、/api/outbox 别的 Host 403", http("GET", "/api/sources", host=False)[0] == 403 and http("GET", "/api/outbox", host=False)[0] == 403, None)

# 删目的地：它还没发完的批次丢掉（发送线程不用一批批搁置、提醒），收件箱里这些记成失败「目的地已删除」
s, d = http("POST", "/api/destination-add", {"name": "临时", "type": "webhook", "url": "https://tmp.example/h", "content": "records"}, csrf=TOKEN)
TMP = d.get("id")
fail_post.append(dest.URLError("refused"))
http("POST", "/api/inbox-send", {"id": "a@chatroom:1", "dest": TMP}, csrf=TOKEN)
fail_post.clear()
tmp_batch = app.outbox.item_batch(TMP, "a@chatroom:1")[1]
s, d = http("POST", "/api/destination-delete", {"id": TMP}, csrf=TOKEN)
check("destination-delete：没发完的批次丢掉，收件箱记失败「目的地已删除」，发件流状态里没有它", s == 200 and tmp_batch
      and app.outbox.batch(tmp_batch, TMP)["status"] == "discarded" and TMP not in http("GET", "/api/outbox")[1]
      and [(x["id"], x["state"], x["detail"]) for x in in_group(1) if x["id"] == TMP] == [(TMP, "failed", "目的地已删除")], (s, d, in_group(1)))
posted.clear()
app.sender.step(time.time() + 3600)
check("……发送线程之后不再发它", posted == [], posted)
check("destination-delete 没有这个目的地 400", http("POST", "/api/destination-delete", {"id": TMP}, csrf=TOKEN)[0] == 400, None)

s, d = http("GET", "/api/events")
seq0 = d.get("seq", -1)
check("/api/events 不带 after 只给最新游标", s == 200 and d.get("events") == [] and isinstance(seq0, int) and seq0 >= 0, d)
app.inbox.add_event("message", "群A · 张三：新", GID, "a@chatroom:1")
s, d = http("GET", "/api/events?after=%d" % seq0)
check("/api/events?after= 给游标之后的事件和新游标", s == 200 and d["seq"] == seq0 + 1 and [e["text"] for e in d["events"]] == ["群A · 张三：新"], (s, d))
check("/api/events after 不对 400，别的 Host 403", http("GET", "/api/events?after=x")[0] == 400 and http("GET", "/api/events?after=-1")[0] == 400
      and http("GET", "/api/events", host=False)[0] == 403, None)

s, d = http("POST", "/api/inbox-read", {"ids": ["a@chatroom:1"]}, csrf=TOKEN)
rev0 = app.inbox.rev
check("inbox-read 按 id 标已读，返回各组未读数（共有的那条在两个组里都算）和碰到的会话各自的未读数 chat_unread",
      s == 200 and d == {"unread": {"all": 7, GID: 6, G2: 1, G3: 0}, "chat_unread": {"a@chatroom": 6}}, (s, d))
s, d = http("POST", "/api/inbox-read", {"group": G2}, csrf=TOKEN)
check("inbox-read 按组标已读后未读数变；chat_unread 是空的（页面整个重读）", s == 200 and d == {"unread": {"all": 6, GID: 6, G2: 0, G3: 0}, "chat_unread": {}}, (s, d))
s, d = http("GET", "/api/inbox")
check("标了已读的不在未读视图里", [x["id"] for x in d["items"]] == ["a@chatroom:%d" % n for n in range(7, 1, -1)] and d["unread"]["all"] == 6, d)
s, d = http("GET", "/api/inbox-chats?unread=1")
s2, d2 = http("GET", "/api/inbox-chats?unread=1&group=" + G2)
s3, d3 = http("GET", "/api/inbox-chats")
check("/api/inbox-chats?unread=1 只列有未读的会话（已读光的不列，加 group 也一样）；不带还是都列",
      s == 200 and [(c["id"], c["unread"]) for c in d["chats"]] == [("a@chatroom", 6)] and s2 == 200 and d2["chats"] == []
      and s3 == 200 and [(c["id"], c["unread"]) for c in d3["chats"]] == [("wxid_z", 0), ("a@chatroom", 6)], (d, d2, d3))
s, d = http("POST", "/api/inbox-read", {"group": "all"}, csrf=TOKEN)
check("inbox-read group=all 全部标已读；chat_unread 是空的", s == 200 and d == {"unread": {"all": 0, GID: 0, G2: 0, G3: 0}, "chat_unread": {}}
      and http("GET", "/api/state")[1]["unread"] == 0, (s, d))
check("标已读不动 inbox_rev（它只数收进新消息）", http("GET", "/api/state")[1]["inbox_rev"] == rev0 == app.inbox.rev, (rev0, app.inbox.rev))
check("inbox-read 什么都没指定、ids 不是 id 列表 400，没令牌 403", http("POST", "/api/inbox-read", {}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-read", {"ids": "a"}, csrf=TOKEN)[0] == 400 and http("POST", "/api/inbox-read", {"ids": [1]}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-read", {"group": 5}, csrf=TOKEN)[0] == 400 and http("POST", "/api/inbox-read", {"group": "all"})[0] == 403, None)
check("inbox-read 空的 ids 不算错（页面没有可标的时照发），chat_unread 是空的",
      http("POST", "/api/inbox-read", {"ids": []}, csrf=TOKEN) == (200, {"unread": {"all": 0, GID: 0, G2: 0, G3: 0}, "chat_unread": {}}), None)
s, d = http("POST", "/api/inbox-unread", {"ids": ["a@chatroom:3", "wxid_z:8", "没有这条"]}, csrf=TOKEN)
s2, d2 = http("GET", "/api/inbox")
check("inbox-unread 把这几条标回未读（没有的 id 跳过），返回各组未读数和碰到的会话各自的未读数 chat_unread", s == 200
      and d == {"unread": {"all": 2, GID: 1, G2: 1, G3: 0}, "chat_unread": {"a@chatroom": 1, "wxid_z": 1}}
      and s2 == 200 and [x["id"] for x in d2["items"]] == ["wxid_z:8", "a@chatroom:3"], (s, d, d2))
check("inbox-unread 空的 ids 不算错", http("POST", "/api/inbox-unread", {"ids": []}, csrf=TOKEN)
      == (200, {"unread": {"all": 2, GID: 1, G2: 1, G3: 0}, "chat_unread": {}}), None)
check("标未读也不动 inbox_rev", http("GET", "/api/state")[1]["inbox_rev"] == rev0, (rev0, app.inbox.rev))
check("inbox-unread 没有 ids、ids 不是 id 列表 400，没令牌 403", http("POST", "/api/inbox-unread", {}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-unread", {"ids": "a@chatroom:3"}, csrf=TOKEN)[0] == 400 and http("POST", "/api/inbox-unread", {"ids": [1]}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-unread", {"ids": ["x" * 201]}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-unread", {"ids": ["a@chatroom:2"]})[0] == 403 and http("GET", "/api/state")[1]["unread"] == 2, None)
s, d = http("POST", "/api/inbox-read", {"chat": "a@chatroom"}, csrf=TOKEN)
s2, d2 = http("GET", "/api/inbox-chats?unread=1")
check("inbox-read chat 把这个会话全部标已读，别的会话不动，返回各组未读数；chat_unread 是 {这个会话: 0}", s == 200
      and d == {"unread": {"all": 1, GID: 0, G2: 1, G3: 0}, "chat_unread": {"a@chatroom": 0}}
      and [(c["id"], c["unread"]) for c in d2["chats"]] == [("wxid_z", 1)], (s, d, d2))
check("inbox-read chat 不是字符串 400（连着没令牌 403），没有的会话照常 200 什么也不标", http("POST", "/api/inbox-read", {"chat": 5}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/inbox-read", {"chat": ["a@chatroom"]}, csrf=TOKEN)[0] == 400 and http("POST", "/api/inbox-read", {"chat": "a@chatroom"})[0] == 403
      and http("POST", "/api/inbox-read", {"chat": "nope@chatroom"}, csrf=TOKEN)
      == (200, {"unread": {"all": 1, GID: 0, G2: 1, G3: 0}, "chat_unread": {"nope@chatroom": 0}}), None)
s, d = http("POST", "/api/inbox-read", {"chat": "wxid_z"}, csrf=TOKEN)
check("inbox-read chat 标完，未读都清了", s == 200 and d == {"unread": {"all": 0, GID: 0, G2: 0, G3: 0}, "chat_unread": {"wxid_z": 0}} and http("GET", "/api/inbox-chats?unread=1")[1]["chats"] == [], (s, d))
for gid in (G2, G3):
    http("POST", "/api/group-delete", {"id": gid}, csrf=TOKEN)

# 提取历史（回填）：backfill-start → 扫描到 ready → confirm → done；任务字典照 Backfill 的 13 个键
app.settings.save({"retention_days": 0})  # 一直留：起点早于保留期会被夹（见 test_backfill），这里的测试数据是 2026-12 初的，别让结果跟着真实日期变
cur = json.loads(Path(STATE).read_text())
K_LINES = ["[2026-12-01 09:01] 张三: 历史一", "[2026-12-01 09:02] 李四: 历史二", "[2026-12-02 10:00] 张三: 历史三"]
K_DAYS = len({wr.taipei_day(monitor.line_time(x[1:17])) for x in K_LINES})  # 回填一窗是台北的一天，每窗入队一批
set_state({**cur, "sessions": cur["sessions"] + [{"chat": "群K", "username": "k@chatroom", "is_group": True, "timestamp": 1000}],
           "history": {**cur["history"], "群K": {"username": "k@chatroom", "messages": K_LINES}}})
s, d = http("POST", "/api/group-save", {"name": "回填", "chats": ["k@chatroom"], "destinations": [PULL], "archive": False}, csrf=TOKEN)
GK = d["group"]["id"]
check("GET /api/backfill：还没有任务是 null", http("GET", "/api/backfill?group=" + GK) == (200, {"job": None}), http("GET", "/api/backfill?group=" + GK))
check("GET /api/backfill：没有这个组、没给组 400，别的 Host 403", http("GET", "/api/backfill?group=nope")[0] == 400 and http("GET", "/api/backfill")[0] == 400
      and http("GET", "/api/backfill?group=" + GK, host=False)[0] == 403, None)
bad_start = {"没有这个组": {"group": "nope", "start": "", "then_run": False}, "日期不对": {"group": GK, "start": "2026-13-01", "then_run": False},
             "日期格式不对": {"group": GK, "start": "2026/12/01", "then_run": False}, "start 不是字符串": {"group": GK, "start": 0, "then_run": False},
             "then_run 不是布尔值": {"group": GK, "start": "", "then_run": "yes"}, "缺组": {"start": "", "then_run": False},
             "起点在未来": {"group": GK, "start": "2999-01-01", "then_run": False}}
got = {k: http("POST", "/api/backfill-start", v, csrf=TOKEN) for k, v in bad_start.items()}
check("backfill-start：组、日期、then_run 不对 400", all(x[0] == 400 and x[1].get("error") for x in got.values()), got)
check("backfill-start / confirm / cancel 没令牌 403", http("POST", "/api/backfill-start", {"group": GK, "start": "", "then_run": False})[0] == 403
      and http("POST", "/api/backfill-confirm", {"job": 1})[0] == 403 and http("POST", "/api/backfill-cancel", {"job": 1})[0] == 403, None)
def poll_job(gid, want, limit=10.0):
    end = time.time() + limit
    while time.time() < end:
        job = http("GET", "/api/backfill?group=" + gid)[1]["job"]
        if job and job["state"] in want:
            return job
        time.sleep(0.05)
    return http("GET", "/api/backfill?group=" + gid)[1]["job"]
s, d = http("POST", "/api/backfill-start", {"group": GK, "start": "2026-12-01", "then_run": False}, csrf=TOKEN)
JOB = d.get("job", {}).get("id")
check("backfill-start：回 {job}，起点是台北那天 0 点", s == 200 and set(d) == {"job"} and d["job"]["group_id"] == GK and d["job"]["state"] in ("scanning", "ready")
      and d["job"]["start_ts"] == wr.taipei_midnight("2026-12-01") and d["job"]["then_run"] is False, (s, d))
check("同一个组正在提取历史：再开始 400", http("POST", "/api/backfill-start", {"group": GK, "start": "", "then_run": False}, csrf=TOKEN)[0] == 400, None)
job = poll_job(GK, ("ready",))
check("扫描完 ready：任务字典 13 个键，每个会话的条数、合计", job and set(job) == {"id", "group_id", "state", "start_ts", "then_run", "chats", "total", "queued",
      "zip", "zip_error", "error", "eta_min", "clamped_from"} and job["clamped_from"] is None and job["state"] == "ready" and job["total"] == 3 and [c["count"] for c in job["chats"]] == [3]
      and job["chats"][0]["name"] == "群K", job)
got = {k: http("POST", "/api/backfill-confirm", v, csrf=TOKEN) for k, v in {"没有这个任务": {"job": 999999}, "job 不是整数": {"job": "1"},
       "job 是布尔值": {"job": True}, "缺 job": {}}.items()}
check("backfill-confirm：任务不对 400", all(x[0] == 400 for x in got.values()), got)
got = {(a, j): http("POST", "/api/" + a, {"job": j}, csrf=TOKEN) for a in ("backfill-confirm", "backfill-cancel") for j in (10 ** 30, 2 ** 63, web.CURSOR_MAX + 1, -1)}
check("backfill-confirm / cancel：任务号极大、超过 CURSOR_MAX、负数都是 400（不是 500）", all(x[0] == 400 and x[1].get("error") for x in got.values()),
      {k: v for k, v in got.items() if v[0] != 400})
s, d = http("POST", "/api/backfill-confirm", {"job": JOB}, csrf=TOKEN)
check("backfill-confirm：回 {job}（推送中或已完成）", s == 200 and set(d) == {"job"} and d["job"]["id"] == JOB and d["job"]["state"] in ("running", "done"), (s, d))
job = poll_job(GK, ("done", "failed"))
check("推完 done：3 条放进发件流，zip 存好了", job and job["state"] == "done" and job["queued"] == 3 and job["zip"] and Path(job["zip"]).is_file()
      and Path(job["zip"]).parent == wr.EXPORT_DIR, job)
check("……进了这个组的收件箱、直接算已读；发件流里排着等拉取口来取", sorted(x["id"] for x in app.inbox.list(GK, "all", None, 50)["items"]) == ["k@chatroom:1", "k@chatroom:2", "k@chatroom:3"]
      and app.unread()[GK] == 0, app.unread())
check("……收件箱记排队中，/api/outbox 拉取口排队数是批数（台北的一天一批）", all([(x["id"], x["state"]) for x in i["deliveries"]] == [(PULL, "queued")] for i in app.inbox.list(GK, "all", None, 50)["items"])
      and http("GET", "/api/outbox")[1][PULL]["queued"] == K_DAYS, (K_DAYS, http("GET", "/api/outbox")[1][PULL]))
check("backfill-confirm 已经结束的任务 400；backfill-cancel 已经结束的原样给回", http("POST", "/api/backfill-confirm", {"job": JOB}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/backfill-cancel", {"job": JOB}, csrf=TOKEN)[1]["job"]["state"] == "done", None)
s, d = http("POST", "/api/backfill-start", {"group": GK, "start": "", "then_run": False}, csrf=TOKEN)
s2, d2 = http("POST", "/api/backfill-cancel", {"job": d["job"]["id"]}, csrf=TOKEN)
check("backfill-start 空起点 = 全部（start_ts null）；backfill-cancel 回 {job}，已取消", s == 200 and d["job"]["start_ts"] is None
      and s2 == 200 and set(d2) == {"job"} and d2["job"]["state"] == "cancelled", (d, d2))
check("backfill-cancel：任务不对 400", http("POST", "/api/backfill-cancel", {"job": 999999}, csrf=TOKEN)[0] == 400
      and http("POST", "/api/backfill-cancel", {"job": None}, csrf=TOKEN)[0] == 400, None)
s, d = http("POST", "/api/backfill-start", {"group": GK, "start": "", "then_run": False}, csrf=TOKEN)
gone_job = d["job"]["id"]
s2, d2 = http("POST", "/api/group-delete", {"id": GK}, csrf=TOKEN)
check("删组：有进行中的提取历史先取消", s2 == 200 and app.outbox.job(gone_job)["state"] == "cancelled" and GK not in [g["id"] for g in app.monitor.groups()],
      app.outbox.job(gone_job))

# ---------- 目的地挂起、「全部重试」「全部丢弃」、更新令牌、拉取口换令牌 ----------
s, d = http("POST", "/api/destination-add", {"name": "挂起的", "type": "webhook", "url": "https://hold.example/h", "content": "records"}, csrf=TOKEN)
HD = d.get("id")
RG = {"id": "gR", "name": "R 组"}
rrec = lambda n: mrec(n, 30000 + n, chat=("r@chatroom", "群R"))
app.inbox.add("gR", [rrec(n) for n in range(31, 37)], read=True)
enq = lambda *ns: [app.outbox.enqueue(app.destinations.get(HD), RG, [rrec(n)], "live", app.source.source_id, time.time())[0] for n in ns]
in_r = lambda n: [(x["id"], x["state"], x["detail"]) for x in {m["id"]: m["deliveries"] for m in app.inbox.list("gR", "all", None, 50)["items"]}["r@chatroom:%d" % n]
                  if x["id"] == HD]
HB = enq(31, 32, 33)
posted.clear()
fail_post.append(dest.HTTPError("https://hold.example/h", 401, "no", {}, None))
app.sender.step(time.time())
fail_post.clear()
st_hd = http("GET", "/api/outbox")[1].get(HD, {})
check("/api/outbox：目的地级的错（令牌不对）挂起整个目的地——hold 带原因（含怎么办）、永久；只搁置这一批，后面两批留在队里",
      (st_hd.get("hold") or {}).get("permanent") is True and "令牌不对" in st_hd["hold"]["reason"] and "更新令牌" in st_hd["hold"]["reason"]
      and [p["batch_id"] for p in st_hd["parked"]] == HB[:1] and st_hd["queued"] == 2 and len(posted) == 1, st_hd)
bad_all = {"没有这个目的地": {"dest": "gone"}, "缺 dest": {}, "dest 不是字符串": {"dest": 5}, "dest 太长": {"dest": "x" * 200}}
for act in ("outbox-retry-all", "outbox-discard-all"):
    got = {k: http("POST", "/api/" + act, v, csrf=TOKEN) for k, v in bad_all.items()}
    check(act + "：目的地不对 400", all(x[0] == 400 and x[1].get("error") for x in got.values()), got)
    check(act + "：没令牌、Origin 不对 403", http("POST", "/api/" + act, {"dest": HD})[0] == 403
          and http("POST", "/api/" + act, {"dest": HD}, csrf=TOKEN, origin=False)[0] == 403, None)
check("……都没动它（还挂着、还搁着）", http("GET", "/api/outbox")[1][HD] == st_hd, http("GET", "/api/outbox")[1][HD])
s, d = http("POST", "/api/outbox-retry-all", {"dest": HD}, csrf=TOKEN)
st_hd = http("GET", "/api/outbox")[1][HD]
check("outbox-retry-all：搁置的全部放回发件流、解除挂起，回 {ok, batches: 放回了几批}；收件箱里放回的那批又是排队中",
      s == 200 and d == {"ok": True, "batches": 1} and st_hd["hold"] is None and st_hd["parked"] == [] and st_hd["queued"] == 3
      and in_r(31) == [(HD, "queued", "已排进发件流")], (s, d, st_hd, in_r(31)))
for _ in range(3):
    app.sender.step(time.time())
check("……发送线程接着一批批发出去", http("GET", "/api/outbox")[1][HD]["queued"] == 0 and len(posted) == 4 and in_r(31)[0][1] == "sent", (len(posted), in_r(31)))
s, d = http("POST", "/api/outbox-retry-all", {"dest": HD}, csrf=TOKEN)
check("outbox-retry-all 没有搁置的：200，放回 0 批（只把排队的计时清零、解除挂起）", s == 200 and d == {"ok": True, "batches": 0}, (s, d))
HB2 = enq(34, 35, 36)
fail_post.append(dest.HTTPError("https://hold.example/h", 401, "no", {}, None))
app.sender.step(time.time())
fail_post.clear()
n_posted = len(posted)
s, d = http("POST", "/api/outbox-discard-all", {"dest": HD}, csrf=TOKEN)
st_hd = http("GET", "/api/outbox")[1][HD]
check("outbox-discard-all：排队的和搁置的全部丢弃、解除挂起，回 {ok, batches: 丢了几批}；收件箱里这些记失败「已丢弃」",
      s == 200 and d == {"ok": True, "batches": 3} and (st_hd["queued"], st_hd["parked"], st_hd["hold"]) == (0, [], None)
      and all(in_r(n) == [(HD, "failed", "已丢弃")] for n in (34, 35, 36)) and all(app.outbox.batch(b, HD)["status"] == "discarded" for b in HB2),
      (s, d, st_hd, [in_r(n) for n in (34, 35, 36)]))
s, d = http("POST", "/api/inbox-send", {"id": "r@chatroom:35", "dest": HD}, csrf=TOKEN)
app.sender.step(time.time() + 7200)
check("……丢弃过的再「发到…」：不发，说清楚不会再发到这个目的地；发送线程也不再发它们", s == 200 and d["ok"] is False
      and "不会再发到这个目的地" in d["detail"] and len(posted) == n_posted, (s, d, len(posted) - n_posted))
s, d = http("POST", "/api/outbox-discard-all", {"dest": HD}, csrf=TOKEN)
check("outbox-discard-all 什么都没有：200，丢了 0 批", s == 200 and d == {"ok": True, "batches": 0}, (s, d))

# 更新令牌：WeImporter、前哨存进钥匙串，webhook 换对方令牌；目的地 id 不变，回应里不带令牌
kept = []
real_wi_token, real_kc_token = dest._weimporter_token, dest.gateway.keychain_token
dest._weimporter_token = lambda key, token=None: kept.append((key, token)) or "W" * 40
dest.gateway.keychain_token = lambda gw, token=None: kept.append((gw, token)) or "T" * 40
try:
    s_q, d_q = http("POST", "/api/destination-add", {"type": "qianshao", "name": "前哨", "url": "https://ingest.example.org", "content": "links", "password": "P" * 40}, csrf=TOKEN)
    QS = d_q.get("id")
    kept.clear()
    s1, d1 = http("POST", "/api/destination-update-token", {"dest": WIM, "token": " " + "N" * 40 + " "}, csrf=TOKEN)
    s2, d2 = http("POST", "/api/destination-update-token", {"dest": QS, "token": "Q" * 40}, csrf=TOKEN)
    s3, d3 = http("POST", "/api/destination-update-token", {"dest": HD, "token": "NEWBEARER"}, csrf=TOKEN)
    bad_tok = {"太短": {"dest": WIM, "token": "short"}, "拉取口不能更新（用换令牌）": {"dest": PULL, "token": "N" * 40},
               "没有这个目的地": {"dest": "gone", "token": "N" * 40}, "缺令牌": {"dest": WIM}, "令牌不是字符串": {"dest": WIM, "token": 5},
               "缺 dest": {"token": "N" * 40}, "令牌太长": {"dest": WIM, "token": "N" * 600}}
    n_kept = len(kept)
    got = {k: http("POST", "/api/destination-update-token", v, csrf=TOKEN) for k, v in bad_tok.items()}
finally:
    dest._weimporter_token, dest.gateway.keychain_token = real_wi_token, real_kc_token
check("destination-update-token WeImporter：存进钥匙串里这个目的地自己的一项（去掉首尾空白），回 {ok}，不回令牌", s1 == 200 and d1 == {"ok": True}
      and kept[:1] == [("https://wi.example.org\n" + WIM, "N" * 40)], (s1, d1, kept))
check("destination-update-token 前哨：存进前哨网关的钥匙串项", s_q == 200 and s2 == 200 and d2 == {"ok": True}
      and kept[1:2] == [("https://ingest.example.org", "Q" * 40)], (s_q, d_q, s2, d2, kept))
posted.clear()
http("POST", "/api/destination-test", {"id": HD}, csrf=TOKEN)
check("destination-update-token webhook：换对方令牌，之后推送带新的 Bearer；id 不变", s3 == 200 and d3 == {"ok": True}
      and app.destinations.get(HD)["bearer"] == "NEWBEARER" and posted and posted[-1]["headers"].get("authorization") == "Bearer NEWBEARER", (s3, d3, posted[-1:]))
check("destination-update-token：令牌不对、拉取口、没有这个目的地、缺字段 400，钥匙串没动", all(x[0] == 400 and x[1].get("error") for x in got.values())
      and len(kept) == n_kept and "换一个令牌" in got["拉取口不能更新（用换令牌）"][1]["error"], got)
check("destination-update-token / rotate-token：没令牌 403", http("POST", "/api/destination-update-token", {"dest": HD, "token": "x"})[0] == 403
      and http("POST", "/api/destination-rotate-token", {"dest": PULL})[0] == 403, None)
s, d = http("POST", "/api/destination-rotate-token", {"dest": PULL}, csrf=TOKEN)
NEW_PULL = d.get("token", "")
check("destination-rotate-token 拉取口：回一次性的新令牌和 note；新的认得、旧的立刻不认；destinations.json 里没有明文", s == 200 and set(d) == {"token", "note"}
      and len(NEW_PULL) >= 43 and "只显示这一次" in d["note"] and (app.destinations.by_token(NEW_PULL) or {}).get("id") == PULL
      and app.destinations.by_token(PULL_TOKEN) is None and NEW_PULL not in app.destinations.path.read_text(encoding="utf-8"), (s, d))
got = {k: http("POST", "/api/destination-rotate-token", v, csrf=TOKEN) for k, v in {"不是拉取口": {"dest": HD}, "没有这个目的地": {"dest": "gone"}, "缺 dest": {}}.items()}
check("destination-rotate-token：不是拉取口、没有这个目的地、缺 dest 400", all(x[0] == 400 and x[1].get("error") for x in got.values()), got)
for gone in (QS, HD):
    http("POST", "/api/destination-delete", {"id": gone}, csrf=TOKEN)

# 发送线程的保留期接设置：拉取口没人来取的批次、搁置的批次，过了「保留多久」由发送线程每小时清掉（0 = 一直留）
old_pull = app.outbox.enqueue(app.destinations.get(PULL), RG, [rrec(40)], "live", app.source.source_id, time.time() - 40 * 86400)[0]
app.settings.save({"retention_days": 0})
app.sender.maintain(time.time())
kept_forever = app.outbox.batch(old_pull, PULL) is not None
app.settings.save({"retention_days": 30})
app.sender.maintain(time.time())
check("发送线程按设置里的保留期清发件流：一直留（0）不删；30 天时删掉 40 天前没人来取的拉取口批次", kept_forever and app.outbox.batch(old_pull, PULL) is None,
      (kept_forever, app.outbox.batch(old_pull, PULL)))
app.settings.save({"retention_days": 0})

# 存 JSONL：同一个组的监控和提取历史用同一个 Archive（同一把锁），同一天的文件不会两边同时写
ga = {"id": "ga", "name": "存档组"}
check("archive_for：同一个组每次给同一个 Archive，监控和提取历史共用", app.monitor.archive_for(ga) is app.monitor.archive_for(ga) is app.backfill.archive_for(ga)
      and app.monitor.archive_for(ga).root == Path(app.settings.archive_dir()) / "存档组", app.monitor.archive_for(ga).root)
check("……别的组是别的 Archive", app.monitor.archive_for({"id": "gb", "name": "别的组"}) is not app.monitor.archive_for(ga), None)

# 组页「暂停」是用户的暂停（提取历史做完不再开回来，见 test_backfill）；「开始」不算
s, d = http("POST", "/api/group-save", {"name": "暂停看看", "chats": ["a@chatroom"]}, csrf=TOKEN)
GP = d["group"]["id"]
http("POST", "/api/group-run", {"id": GP, "running": True}, csrf=TOKEN)
before_pause = app.monitor.paused_at(GP)
http("POST", "/api/group-run", {"id": GP, "running": False}, csrf=TOKEN)
check("group-run 暂停算用户暂停（记下时间），开始不记", before_pause is None and isinstance(app.monitor.paused_at(GP), float), (before_pause, app.monitor.paused_at(GP)))
http("POST", "/api/group-delete", {"id": GP}, csrf=TOKEN)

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
# 拉取口开着、但启动时地址还没起来（Tailscale、局域网晚到）：控制台每 FEED_RETRY_SEC 秒再试一次，起来了就不再试
busy_sock = socket.socket()
busy_sock.bind(("127.0.0.1", 0)); busy_sock.listen()
late_dir = tmpdir()
cfg_in(late_dir)
late_cfg = json.loads((late_dir / "settings.json").read_text())
(late_dir / "settings.json").write_text(json.dumps({**late_cfg, "feed": {"on": True, "host": "127.0.0.1", "port": busy_sock.getsockname()[1]}}))
real_retry_sec, web.FEED_RETRY_SEC = web.FEED_RETRY_SEC, 0.1
try:
    srv7, app7 = web.make_server(late_dir / "config.json", 0)
    srv7.server_close()
    first = (app7.feed, app7.feed_error)
    busy_sock.close()
    late_up = False
    for _ in range(60):
        if app7.feed is not None:
            late_up = True
            break
        time.sleep(0.05)
finally:
    web.FEED_RETRY_SEC = real_retry_sec
    busy_sock.close()
check("启动时拉取口起不来（端口被占）：控制台照常起来、说原因；端口空出来后，重试线程自己把它起来", first[0] is None and "占用" in first[1]
      and late_up and app7.feed_state()["running"] is True and app7.feed_state()["error"] == "", (first, app7.feed_state()))
app7.monitor.request_stop(remember=False)
app7.close()
check("……控制台退出时（close）重试线程和自更新线程停下、拉取口放开端口",
      not app7.feed_thread.is_alive() and app7.updater._loop_thread is None and app7.feed is None,
      (app7.feed_thread.is_alive(), app7.updater._loop_thread, app7.feed))
# 发件流打不开（outbox.db 坏了）：控制台照常起来，活动里说原因；发送线程、拉取口不起；提取历史、发件流操作、手动发送回 400 说原因；
# 监控照「发件流写不进去」处理（进收件箱、存 JSON 照做，有目的地的组游标不动，下一轮重来）
bad_dir = tmpdir()
cfg_bad = cfg_in(bad_dir)
bad_dir.joinpath("outbox.db").write_bytes(b"this is not a sqlite database" * 100)
srv6, app6 = web.make_server(cfg_bad, 0)
check("发件流打不开：控制台照常起来，原因记在 outbox_error 和活动里，发送线程没起", "发件流" in app6.outbox_error
      and any(a["kind"] == "error" and "发件流" in a["detail"] for a in app6.monitor.activity) and app6.sender._thread is None, (app6.outbox_error, app6.monitor.activity))
check("……监控拿到的发件流一写就抛 sqlite3.Error（游标不动、下一轮重来）", app6.monitor.outbox is app6.outbox
      and _raises(lambda: app6.outbox.enqueue({"id": "d"}, {"id": "g"}, [], "live", "s", 0), sqlite3.Error), None)
app6.inbox.add("g", [mrec(1, int(time.time()))])
D6 = app6.destinations.add({"name": "钩子", "type": "webhook", "url": "https://h.example/x", "content": "records"})["id"]
check("……提取历史、发件流操作、手动发送都说发件流打不开（400）", all(_raises(lambda a=a, d=d: app6.action(a, d), ValueError, "发件流")
      for a, d in [("backfill-start", {"group": "x", "start": "", "then_run": False}), ("backfill-confirm", {"job": 1}), ("backfill-cancel", {"job": 1}),
                   ("outbox-retry", {"dest": D6, "batch": "y"}), ("outbox-discard", {"dest": D6, "batch": "y"}),
                   ("outbox-retry-all", {"dest": D6}), ("outbox-discard-all", {"dest": D6}),
                   ("inbox-send", {"id": "a@chatroom:1", "dest": D6})]), None)
saved_http = Handler, server, PORT
Handler, server, PORT = srv6.RequestHandlerClass, srv6, srv6.server_port
try:
    s_o, d_o = http("GET", "/api/outbox")
    s_b, d_b = http("GET", "/api/backfill?group=x")
    s_st, d_st = http("GET", "/api/state")
    app6.action("settings-save", {"feed": {"on": True, "host": "127.0.0.1", "port": free_port()}})
    s_f, d_f = http("GET", "/api/state")
    s_g, d_g = http("POST", "/api/group-save", {"name": "照样能建", "chats": ["a@chatroom"]}, csrf=d_st.get("csrf"))
    s_gd, _ = http("POST", "/api/group-delete", {"id": d_g.get("group", {}).get("id", "")}, csrf=d_st.get("csrf"))
    s_dd, _ = http("POST", "/api/destination-delete", {"id": D6}, csrf=d_st.get("csrf"))
finally:
    Handler, server, PORT = saved_http
    srv6.server_close()
check("……/api/outbox、/api/backfill 回 500 说原因；/api/state 带 outbox_error 且 outbox_ver 为 0",
      s_o == 500 and "发件流" in d_o["error"] and s_b == 500 and "发件流" in d_b["error"]
      and s_st == 200 and d_st.get("outbox_error") == app6.outbox_error and d_st.get("outbox_ver") == 0,
      (s_o, d_o, s_b, d_b, d_st.get("outbox_error"), d_st.get("outbox_ver")))
app6.close()
check("……开拉取口：设置照存，拉取口不起，feed.error 说发件流打不开", d_f["feed"]["on"] is True and d_f["feed"]["running"] is False
      and "发件流" in d_f["feed"]["error"] and app6.feed is None, d_f.get("feed"))
check("……建组、删组、删目的地照常", s_g == 200 and s_gd == 200 and s_dd == 200, (s_g, s_gd, s_dd))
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
# /api/messages 的 at：取到这一秒为止，focus 是 at 那一分钟里最后一条的下标，那一分钟里一条都没有（含空页）是 null
# （stub 不按 --end-time 筛，几条都会给回来，所以这里看的是 focus 怎么在这一页里挑）
s, d = http("GET", "/api/messages?chat=%E7%BE%A4H&at=" + str(AT(9, 9)))
argv = Path(STATE + ".argv").read_text().splitlines()[-1]
check("/api/messages 带 at：--end-time 取到这一秒，focus 指向 at 那一分钟里的那条",
      s == 200 and '"--end-time", "2026-12-01 09:09:00"' in argv and d["focus"] == 1 and d["messages"][1]["text"] == "乙", (s, argv, d.get("focus")))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4H&at=" + str(AT(9, 10)))
check("/api/messages at：那一分钟里有几条取最后一条", s == 200 and d["focus"] == 3 and d["messages"][3]["text"] == "丁", d.get("focus"))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4H&at=" + str(AT(9, 8)))
check("/api/messages at：focus 可以是第 0 条", s == 200 and d["focus"] == 0 and d["messages"][0]["text"] == "甲", d.get("focus"))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4H&at=" + str(AT(9, 10, 30)))
check("/api/messages at：at 带秒（09:10:30）也按分钟比：落在 09:10 的最后一条（丁），不是页里的最后一条（戊）",
      s == 200 and d["focus"] == 3 and d["messages"][3]["text"] == "丁" and len(d["messages"]) == 5, (s, d.get("focus"), len(d.get("messages", []))))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4H&at=" + str(AT(9, 12)))
s2, d2 = http("GET", "/api/messages?chat=%E7%BE%A4H&at=" + str(AT(10, 0)))
check("/api/messages at：那一分钟里一条都没有（页里最新的一条在更早的分钟）：focus 是 null，键在，不退到最后一条",
      s == 200 and len(d["messages"]) == 5 and "focus" in d and d["focus"] is None and s2 == 200 and "focus" in d2 and d2["focus"] is None, (s, d.get("focus"), s2, d2.get("focus")))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4H&limit=2&at=" + str(AT(9, 10)))
check("/api/messages at：focus 是回复里 messages 的下标（往前多取、又去掉的那几条不算）",
      s == 200 and [x["text"] for x in d["messages"]] == ["丁", "戊"] and d["focus"] == 0, (s, d.get("focus"), [x["text"] for x in d.get("messages", [])]))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4H&offset=100&at=" + str(AT(9, 10)))
check("/api/messages at：空页的 focus 是 null（键在）", s == 200 and d["messages"] == [] and "focus" in d and d["focus"] is None, (s, d))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4H")
check("/api/messages 不带 at 就没有 focus", s == 200 and "focus" not in d, d)
s, d = http("GET", "/api/messages?keyword=%E4%B8%81&at=" + str(AT(9, 10)))
check("/api/messages at：搜索也带上（取到这一秒为止），focus 照给", s == 200 and d["count"] == 1 and d["focus"] == 0
      and '"--end-time", "2026-12-01 09:10:00"' in Path(STATE + ".argv").read_text().splitlines()[-1], (s, d))
bad = ["abc", "1.5", "-1", "0", str(10 ** 12), "%E2%80%A6", "1e9"]
got = {v: http("GET", "/api/messages?chat=%E7%BE%A4H&at=" + v) for v in bad}
check("/api/messages at 不对 400（不是整数、负数、超出合理范围）", all(x[0] == 400 and x[1].get("error") for x in got.values()), got)
s, d = http("GET", "/api/messages?chat=%E7%BE%A4H&at=")
check("/api/messages 的 at 留空 = 没给（同别的参数，查询串里的空值不算）", s == 200 and "focus" not in d, (s, d))
check("/api/messages 带 at 别的 Host 403", http("GET", "/api/messages?chat=%E7%BE%A4H&at=" + str(AT(9, 9)), host=False)[0] == 403, None)
# 起止日期是台北的日子：传给上游的 --start-time / --end-time 要换成本机时间（起 = 那天台北 0 点，止 = 那天台北 23:59:59）
local_of = lambda ts: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
D_FROM, D_TO = local_of(wr.taipei_midnight("2026-12-01")), local_of(wr.taipei_midnight("2026-12-05") + 86399)
def last_flags():
    a = json.loads(Path(STATE + ".argv").read_text().splitlines()[-1])
    return {f: a[a.index(f) + 1] for f in ("--start-time", "--end-time") if f in a}
s, d = http("GET", "/api/messages?chat=%E7%BE%A4H&start=2026-12-01&end=2026-12-05")
check("/api/messages 的起止日期按台北：换成本机的 --start-time / --end-time（起 = 台北 0 点，止 = 台北 23:59:59）", s == 200 and last_flags() == {"--start-time": D_FROM, "--end-time": D_TO}, (s, last_flags()))
s, d = http("GET", "/api/messages?chat=%E7%BE%A4H&start=2026-12-01&end=2026-12-05&at=" + str(AT(9, 10, 30)))
check("/api/messages 带 at：起点照样按台北换，终点是 at 那一秒（盖过 end）", s == 200 and last_flags() == {"--start-time": D_FROM, "--end-time": local_of(AT(9, 10, 30))}, (s, last_flags()))
s, d = http("POST", "/api/export", {"chat": "群H", "format": "md", "start": "2026-12-01", "end": "2026-12-05"}, csrf=TOKEN)
check("导出 txt / md 的起止日期也按台北换；文件里写的还是台北的日子", s == 200 and last_flags() == {"--start-time": D_FROM, "--end-time": D_TO}
      and "2026-12-01 至 2026-12-05" in d["content"] and D_FROM not in d["content"], (s, last_flags(), d.get("content", "")[:120]))
s, d = http("POST", "/api/export", {"chat": "群H", "format": "json", "end": "2026-12-05"}, csrf=TOKEN)
meta = json.loads(zipfile.ZipFile(d["saved"]).read("messages.json")) if s == 200 else {}
check("导出 JSON 的起止日期也按台北换；zip 里记的查询条件是台北的日子", s == 200 and last_flags() == {"--end-time": D_TO}
      and meta.get("query", {}).get("end") == "2026-12-05", (s, last_flags(), {k: v for k, v in meta.items() if k != "messages"}))
bad_days = {"月份不对": "start=2026-13-01", "格式不对": "end=2026/12/05", "带时刻": "start=2026-12-01%2008%3A00%3A00", "没有横杠": "end=20261205"}
got = {k: http("GET", "/api/messages?chat=%E7%BE%A4H&" + v) for k, v in bad_days.items()}
check("/api/messages 的日期不对 400（不是真日子、格式不对、带时刻、没有横杠）", all(x[0] == 400 and x[1].get("error") for x in got.values()), got)
check("导出的日期不是字符串 400", http("POST", "/api/export", {"chat": "群H", "format": "md", "end": 20261205}, csrf=TOKEN)[0] == 400, None)

web.ASSETS["/js/nope.js"] = ("js/nope.js", "text/javascript")  # 登记了、文件不在
s, d = http("GET", "/js/nope.js")
del web.ASSETS["/js/nope.js"]
check("登记了但文件不在的静态资源：404 JSON，不是异常", s == 404 and d == {"error": "页面不存在。"}, (s, d))
check("records.js、group-editor.js 登记了（text/javascript）", web.ASSETS.get("/js/records.js") == ("js/records.js", "text/javascript")
      and web.ASSETS.get("/js/group-editor.js") == ("js/group-editor.js", "text/javascript"), None)
def raw_get(path, extra="", key=True):
    a, b = socket.socketpair()
    t = threading.Thread(target=_serve_once, args=(Handler, b, server)); t.start()
    if key:
        extra = "X-Console-Key: %s\r\n" % CONSOLE_KEY + extra
    a.sendall(("GET %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n%s\r\n" % (path, PORT, extra)).encode())
    raw = b""
    while chunk := a.recv(65536):
        raw += chunk
    a.close()
    t.join()
    head, body = raw.split(b"\r\n\r\n", 1)
    return int(head.split(b" ", 2)[1]), head.decode("latin-1"), body
for asset in ("/", "/app.js", "/style.css", "/icon.svg", "/js/core.js", "/js/sessions.js", "/js/chats.js", "/js/channels.js", "/js/destinations.js", "/js/records.js", "/js/group-editor.js", "/js/settings.js", "/js/backfill.js", "/js/setup.js"):
    st_a, head_a, body_a = raw_get(asset)
    check("静态资源 %s 200" % asset, st_a == 200 and len(body_a) > 0, (st_a, head_a[:64]))

argv_log = Path(STATE + ".argv")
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
n_fetched = len(fetched)
st, head, body = raw_get("/api/media?k=thumb&p=" + wm._b64("https://mmbiz.qpic.cn/mmbiz_jpg/abc/0"))
check("media 链接缩略图经后端代取（同表情）", st == 200 and body == gif and "image/gif" in head and "private" in head
      and len(fetched) == n_fetched + 1, head)
st, head, body = raw_get("/api/media?k=thumb&p=" + wm._b64("https://evil.example/a.jpg"))
check("media 缩略图不在腾讯域名：404，不发网络请求", st == 404 and len(fetched) == n_fetched + 1, (st, fetched[n_fetched:]))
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

# ---------- 联系人、头像、自己：/api/me、/api/contacts、/api/contact、/api/avatar ----------
# 测试用的假 wechat-cli 不在进程内查库，所以把 pipeline 里拿库路径和自己的微信号的两个函数换掉，指到假库
import wechat_fixtures as fx
import wechat_contacts as wc
FXD = tmpdir()
CDB, HDB = FXD / "contact.db", FXD / "head_image.db"
fx.make_contact_db(CDB)
fx.make_head_db(HDB)
real_wechat_db, real_self_username, real_load = pipeline.wechat_db, pipeline.self_username, wc.load
dbs = {wc.CONTACT_DB: str(CDB), wc.HEAD_DB: str(HDB)}
db_calls = []  # pipeline.wechat_db 被问过哪些库（头像库的路径 App 会记 60 秒，看它到底问了几次）
pipeline.wechat_db = lambda cli, rel_key: (db_calls.append(rel_key), dbs.get(rel_key))[1]
pipeline.self_username = lambda cli: "wxid_me"
loads = []
wc.load = lambda path: (loads.append(path), real_load(path))[1]

s, d = http("GET", "/api/me")
check("/api/me：自己的微信号和昵称（自己那一行的 local_type 是 0，不是好友、不在联系人目录里，昵称照样取得到）", (s, d) == (200, {"id": "wxid_me", "name": "Ray"}), (s, d))
check("/api/me：不经过联系人目录（没有读目录，也没用上目录的缓存）", loads == [], loads)
pipeline.self_username = lambda cli: ""
s, d = http("GET", "/api/me")
check("/api/me：认不出自己，两个都是空串", (s, d) == (200, {"id": "", "name": ""}), (s, d))
pipeline.self_username = lambda cli: "wxid_nobody"
s, d = http("GET", "/api/me")
check("/api/me：认出了微信号、联系人里没有这个号，昵称是空串", (s, d) == (200, {"id": "wxid_nobody", "name": ""}), (s, d))
pipeline.self_username = lambda cli: "wxid_a"
s, d = http("GET", "/api/me")
check("/api/me：昵称是昵称，不是备注（自己是有备注的好友时也一样）", (s, d) == (200, {"id": "wxid_a", "name": "Jay"}), (s, d))
pipeline.self_username = lambda cli: "wxid_me"
check("/api/me 别的 Host 403", http("GET", "/api/me", host=False)[0] == 403, None)

s, d = http("GET", "/api/contacts")
check("/api/contacts：200，四种 kind 齐全，每项的字段、分段顺序", s == 200 and set(d) == {"contacts"} and {c["kind"] for c in d["contacts"]} == set(wc.KINDS)
      and all(set(c) == {"id", "name", "remark", "nick", "alias", "kind", "initial", "pinyin", "abbr"} for c in d["contacts"])
      and [c["kind"] for c in d["contacts"]] == ["group", "official", "openim"] + ["friend"] * 6
      and [c["id"] for c in d["contacts"]] == fx.LISTED_IDS, (s, d))
s, d = http("GET", "/api/contacts")
check("/api/contacts：库没变就用缓存，不重读", len(loads) == 1, loads)
st_c = os.stat(CDB)
os.utime(CDB, ns=(st_c.st_atime_ns, st_c.st_mtime_ns + 10 ** 9))
s, d = http("GET", "/api/contacts")
check("/api/contacts：库的修改时间变了就重读", s == 200 and len(loads) == 2 and len(d["contacts"]) == len(fx.LISTED_IDS), loads)
check("/api/contacts 别的 Host 403", http("GET", "/api/contacts", host=False)[0] == 403, None)
pipeline.self_username = lambda cli: "wxid_a"  # 自己是目录里的好友（阿杰）：不列出来
s, d = http("GET", "/api/contacts")
check("/api/contacts：认出的自己不在目录里，别的照旧", s == 200 and [c["id"] for c in d["contacts"]] == [i for i in fx.LISTED_IDS if i != "wxid_a"], (s, d))
pipeline.self_username = lambda cli: "wxid_me"

s, d = http("GET", "/api/contact?id=123%40chatroom")
check("/api/contact：群有 count 和 members（最多 40 个）", s == 200 and d["count"] == 45 and len(d["members"]) == 40 and d["kind"] == "group", (s, d.get("count")))
s, d = http("GET", "/api/contact?id=wxid_a")
check("/api/contact：人有签名、名字取备注", s == 200 and d["signature"] == "跑长线" and d["name"] == "阿杰" and "members" not in d, (s, d))
s, d = http("GET", "/api/contact?id=wxid_sig")
check("/api/contact：签名取自 extra_buffer 的第 4 号字段", s == 200 and d["signature"] == fx.SIGNATURE, (s, d))
s, d = http("GET", "/api/contact?id=gh_x")
check("/api/contact：公众号的简介是 description（extra_buffer 里的第 4 号字段不顶掉它）", s == 200 and d["signature"] == "做智驾的公众号", (s, d))
s, d = http("GET", "/api/contact?id=wxid_trunc")
check("/api/contact：extra_buffer 截断也不报错，签名退到 description", s == 200 and d["signature"] == "截断时的描述", (s, d))
s, d = http("GET", "/api/contact?id=nobody")
check("/api/contact：没有这个人 404", (s, d) == (404, {"error": "没有这个联系人"}), (s, d))
s, d = http("GET", "/api/contact?id=wxid_s")
check("/api/contact：陌生人不在目录里，404", s == 404, (s, d))
bad_ids = ["", "%01x", "a%0Ab", "%7F", "x" * 201]
got_bad = [http("GET", "/api/contact?id=" + v) for v in bad_ids] + [http("GET", "/api/contact"), http("GET", "/api/contact?other=1")]
check("/api/contact：id 是空、有控制字符、超过 200 字、没给，都是 400", all(r == (400, {"error": "微信号不对。"}) for r in got_bad), got_bad)
check("/api/contact：200 个字还行（找不到是 404 不是 400）", http("GET", "/api/contact?id=" + "x" * 200)[0] == 404, None)
check("/api/contact 别的 Host 403", http("GET", "/api/contact?id=wxid_a", host=False)[0] == 403, None)

st, head, body = raw_get("/api/avatar?u=wxid_a")
check("/api/avatar：200、图片、类型对、私有缓存一天，和 /api/media 同样的安全头",
      st == 200 and body == fx.JPEG and "Content-Type: image/jpeg" in head and "Cache-Control: private, max-age=86400" in head
      and "Cross-Origin-Resource-Policy: same-origin" in head and "Content-Security-Policy: default-src 'none'; sandbox" in head
      and "X-Content-Type-Options: nosniff" in head and "Content-Length: %d" % len(fx.JPEG) in head, head)
st, head, body = raw_get("/api/avatar?u=wxid_b")
check("/api/avatar：PNG", st == 200 and body == fx.PNG and "Content-Type: image/png" in head, head)
st, head, body = raw_get("/api/avatar?u=nobody")
check("/api/avatar：没有这个人 404，浏览器记 5 分钟（页面重画列表时不再问一遍）",
      st == 404 and json.loads(body) == {"error": "没有头像"} and "Cache-Control: private, max-age=300" in head, (st, head, body))
st, head, body = raw_get("/api/avatar?u=wxid_bad")
check("/api/avatar：内容认不出是图片，404", st == 404, (st, body))
got_bad = [raw_get("/api/avatar?u=" + v) for v in ("", "%01x", "x" * 201)] + [raw_get("/api/avatar")]
check("/api/avatar：u 是空、有控制字符、超过 200 字、没给，都是 400", all(r[0] == 400 and json.loads(r[2]) == {"error": "微信号不对。"} for r in got_bad), got_bad)
check("/api/avatar 别的 Host 403", http("GET", "/api/avatar?u=wxid_a", host=False)[0] == 403, None)
check("/api/avatar：id 不对的 400 不记缓存（还是 no-store）", all("Cache-Control: no-store" in r[1] for r in got_bad), got_bad[0][1])

# 头像库的路径 App 记 60 秒：每次现取要拿读微信库的锁，一屏几十张头像同时来取不能都去抢（长查询占着锁时整个页面会跟着排队）
app.head_memo = None
db_calls.clear()
burst = [raw_get("/api/avatar?u=" + u) for u in ("wxid_a", "wxid_b", "wxid_a", "nobody", "wxid_bad", "wxid_b") * 4]
check("头像：60 秒内连来 24 次（有图的、没有的混着），只问了一次头像库路径，结果都对",
      db_calls.count(wc.HEAD_DB) == 1 and [r[0] for r in burst] == [200, 200, 200, 404, 404, 200] * 4, (db_calls, [r[0] for r in burst]))
app.head_memo = (app.head_memo[0], app.head_memo[1] - web.AVATAR_DB_TTL - 1)  # 记的时间推到 60 秒前
raw_get("/api/avatar?u=wxid_a"); raw_get("/api/avatar?u=wxid_b")
check("头像：过了 60 秒再问一次，之后又记住", db_calls.count(wc.HEAD_DB) == 2, db_calls)
# 过期后有一个请求正在刷新（卡在拿读库的锁上）时，别的请求不等它、不再去问，先用上一回的路径
app.head_memo = (app.head_memo[0], app.head_memo[1] - web.AVATAR_DB_TTL - 1)
db_calls.clear()
in_refresh, release = threading.Event(), threading.Event()
slow_db = pipeline.wechat_db
def blocked_db(cli, rel_key):
    db_calls.append(rel_key)
    if rel_key == wc.HEAD_DB:
        in_refresh.set()
        release.wait(10)
    return dbs.get(rel_key)
pipeline.wechat_db = blocked_db
first = []
t_first = threading.Thread(target=lambda: first.append(raw_get("/api/avatar?u=wxid_a")))
t_first.start()
in_refresh.wait(10)
others = [raw_get("/api/avatar?u=wxid_b") for _ in range(3)]  # 第一个请求还卡着，这几个不能跟着卡
check("头像：一个请求在刷新路径时，别的请求用上一回的路径，不等它也不再去问",
      [r[0] for r in others] == [200] * 3 and all(r[2] == fx.PNG for r in others) and db_calls.count(wc.HEAD_DB) == 1 and not first, (db_calls, others[0][0]))
release.set()
t_first.join(10)
pipeline.wechat_db = slow_db
check("头像：刷新完那个请求照样拿到图，之后都用新记下的路径", first and first[0][0] == 200 and first[0][2] == fx.JPEG
      and raw_get("/api/avatar?u=wxid_a")[0] == 200 and db_calls.count(wc.HEAD_DB) == 1, (first and first[0][0], db_calls))

# 库拿不到（没有密钥、微信没装）：目录是空的、名片和头像都说没有、自己认出了但昵称是空串
dbs.clear()
app.head_memo = None  # 头像库的路径记了 60 秒，换了库就清掉
s, d = http("GET", "/api/contacts")
check("库拿不到：/api/contacts 是空列表", (s, d) == (200, {"contacts": []}), (s, d))
check("库拿不到：/api/contact 404、/api/avatar 404", http("GET", "/api/contact?id=wxid_a")[0] == 404 and raw_get("/api/avatar?u=wxid_a")[0] == 404, None)
check("库拿不到：/api/me 有号没昵称", http("GET", "/api/me")[1] == {"id": "wxid_me", "name": ""}, None)
# 库在、读不出来（不是 SQLite 文件）：目录和名片是 500、头像 404，不把这次的结果缓存下来
JUNK = FXD / "junk.db"
JUNK.write_bytes(b"this is not a database" * 100)
dbs.update({wc.CONTACT_DB: str(JUNK), wc.HEAD_DB: str(JUNK)})
app.head_memo = None
s, d = http("GET", "/api/contacts")
check("库读不出来：/api/contacts 是 500（不是空列表）", s == 500 and "联系人" in d["error"], (s, d))
s, d = http("GET", "/api/contact?id=wxid_a")
check("库读不出来：/api/contact 是 500", s == 500 and "联系人" in d["error"], (s, d))
check("库读不出来：/api/avatar 是 404", raw_get("/api/avatar?u=wxid_a")[0] == 404, None)
check("库读不出来：/api/me 照样 200，有号没昵称（不是 500）", http("GET", "/api/me") == (200, {"id": "wxid_me", "name": ""}), http("GET", "/api/me"))
dbs.update({wc.CONTACT_DB: str(CDB), wc.HEAD_DB: str(HDB)})
app.head_memo = None
s, d = http("GET", "/api/contacts")
check("库恢复后目录回来（出错那次没被缓存）", s == 200 and len(d["contacts"]) == len(fx.LISTED_IDS), (s, d))
check("库恢复后 /api/me 的昵称也回来", http("GET", "/api/me")[1] == {"id": "wxid_me", "name": "Ray"}, None)

pipeline.wechat_db, pipeline.self_username, wc.load = real_wechat_db, real_self_username, real_load
app.head_memo = None
check("没有进程内查库（假 wechat-cli）时，pipeline 给 None 和空串", pipeline.wechat_db(STUB, wc.CONTACT_DB) is None and pipeline.self_username(STUB) == "", None)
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

# ---------- 自更新接口与状态版本号（/api/app-update-*、/api/state 里的 app / inbox_ver / outbox_ver） ----------
s_st0, d_st0 = http("GET", "/api/state")
v_in0, v_out0 = d_st0.get("inbox_ver"), d_st0.get("outbox_ver")
app.inbox.add("g-ver", [mrec(901, 90100)])
app.outbox.enqueue(app.destinations.get(PULL), {"id": "g-ver", "name": "版本组"}, [mrec(901, 90100)], "live", app.source.source_id, time.time())
s_st1, d_st1 = http("GET", "/api/state")
check("/api/state 带单调递增的 inbox_ver 和 outbox_ver",
      isinstance(v_in0, int) and isinstance(v_out0, int)
      and d_st1.get("inbox_ver", 0) > v_in0 and d_st1.get("outbox_ver", 0) > v_out0,
      (v_in0, v_out0, d_st1.get("inbox_ver"), d_st1.get("outbox_ver")))

for act in ("app-update-check", "app-update-start", "app-update-apply", "app-update-cancel"):
    s_no_tok, _ = http("POST", "/api/" + act, {})
    s_bad_org, _ = http("POST", "/api/" + act, {}, csrf=TOKEN, origin=False)
    check(act + "：缺 CSRF 或 Origin 不对一律 403", s_no_tok == 403 and s_bad_org == 403, (act, s_no_tok, s_bad_org))

s_chk, d_chk = http("POST", "/api/app-update-check", {}, csrf=TOKEN)
check("POST /api/app-update-check：同步查新版本，返回丰富的 app 快照并写 checked_at",
      s_chk == 200 and d_chk.get("version") == "1.0.0" and d_chk.get("latest") == "1.1.0"
      and d_chk.get("bundled") is False and d_chk.get("can_update") is False
      and d_chk.get("update", {}).get("state") == "available"
      and isinstance(d_chk.get("update", {}).get("checked_at"), int), (s_chk, d_chk))

s_st2, d_st2 = http("GET", "/api/state")
check("/api/state 同步反映 Updater 的 checked_at 与完整 update 字段",
      s_st2 == 200 and set(d_st2.get("app", {})) == {"version", "latest", "url", "bundled", "can_update", "updated_from", "update"}
      and set(d_st2["app"]["update"]) == {"state", "checked_at", "size", "notes", "progress", "error", "error_action"}
      and d_st2["app"]["update"]["checked_at"] == d_chk["update"]["checked_at"], d_st2.get("app"))

app.updater._worker_busy = True
try:
    s_busy, d_busy = http("POST", "/api/app-update-check", {}, csrf=TOKEN)
finally:
    app.updater._worker_busy = False
check("POST /api/app-update-check：已有更新任务在跑时回 409（UpdateBusy）", s_busy == 409 and "进行中" in d_busy.get("error", ""), (s_busy, d_busy))

s_bad_arg, d_bad_arg = http("POST", "/api/app-update-start", {"install": "yes"}, csrf=TOKEN)
check("POST /api/app-update-start：install 不是布尔值 400", s_bad_arg == 400, (s_bad_arg, d_bad_arg))
s_dev, d_dev = http("POST", "/api/app-update-start", {"install": True}, csrf=TOKEN)
check("POST /api/app-update-start：源码/开发模式下拒绝自更新（400 带说明）",
      s_dev == 400 and "源码或开发模式" in d_dev.get("error", ""), (s_dev, d_dev))
os.environ["WEEXPORTER_APP"] = "/private/var/folders/x/AppTranslocation/y/d/微信监控转发.app"
try:
    s_tl, d_tl = http("POST", "/api/app-update-start", {"install": False}, csrf=TOKEN)
finally:
    os.environ.pop("WEEXPORTER_APP", None)
check("POST /api/app-update-start：AppTranslocation 下拒绝自更新（400 提示拖进应用程序）",
      s_tl == 400 and "AppTranslocation" in d_tl.get("error", ""), (s_tl, d_tl))

s_app_dev, d_app_dev = http("POST", "/api/app-update-apply", {}, csrf=TOKEN)
check("POST /api/app-update-apply：源码/开发模式下回 400", s_app_dev == 400 and "源码或开发模式" in d_app_dev.get("error", ""), (s_app_dev, d_app_dev))
s_can, d_can = http("POST", "/api/app-update-cancel", {}, csrf=TOKEN)
check("POST /api/app-update-cancel：回 200 和当前 app 快照", s_can == 200 and d_can.get("version") == "1.0.0", (s_can, d_can))

app.close()
server.server_close()

# 端口被占（旧控制台没停）时要说清楚，不能报成笼统的「读取本地文件、钥匙串或连接关口失败」
busy = socket.socket()
busy.bind(("127.0.0.1", 0))
busy.listen()
busy_env = {**os.environ, "XDG_CONFIG_HOME": str(tmpdir()), "HOME": str(tmpdir())}  # 配置和家目录都指到临时目录：别碰真实的收件箱、存档、「下载」
out, old = [subprocess.run([sys.executable, str(Path(PROJ) / name), "web", "--port", str(busy.getsockname()[1])],
                           capture_output=True, text=True, timeout=30, cwd=PROJ, env=busy_env)
            for name in ("we-exporter", "wechat-cli-upload")]
busy.close()
check("端口被占用时提示先停旧控制台", out.returncode == 1 and "已被占用" in out.stderr and "Ctrl+C" in out.stderr, out.stderr)
check("旧命令 wechat-cli-upload 转发到 we-exporter：端口被占时同样提示", old.returncode == 1 and "已被占用" in old.stderr and "Ctrl+C" in old.stderr, old.stderr)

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

# ---------- 样式守卫：颜色只写在 style.css 的两个 :root 变量块里（浅色一块、深色一块），别处引用 --wx-* ----------
ROOT_RE = _re.compile(r":root\s*\{[^}]*\}")
css = (WEB / "style.css").read_text(encoding="utf-8")
css_rest = _re.sub(r"/\*.*?\*/", "", ROOT_RE.sub("", css), flags=_re.S)  # 去掉两个变量块和注释
css_rest = _re.sub(r"url\(\s*[\"']?data:[^)]*\)", "url()", css_rest)  # data: URI 里的 %23 之类不是颜色
COLOR_RE = _re.compile(r"#(?:[0-9A-Fa-f]{3,4}|[0-9A-Fa-f]{6}|[0-9A-Fa-f]{8})(?![\w-])|\b(?:rgba?|hsla?)\(")  # #id 选择器（#feed-x）不算
leftovers = [ln.strip() for ln in css_rest.splitlines() if COLOR_RE.search(ln)]
check("style.css 的颜色都走变量（两个 :root 变量块之外没有 #十六进制、rgb()、hsl() 字面量）", len(ROOT_RE.findall(css)) == 2 and not leftovers,
      (len(ROOT_RE.findall(css)), leftovers[:5]))
# 深色里自己的绿气泡（#3EB575）上，普通链接色（#7D90A9）只有约 1.25:1 看不见：两个块都要定义 --wx-link-on-self，右侧气泡里的链接要用它
self_link_rule = _re.search(r"[^{}]*data-side=\"out\"[^{}]*\{[^}]*var\(--wx-link-on-self\)", css_rest)
check("自己气泡里的链接用 --wx-link-on-self（浅色、深色两个 :root 块都定义；右侧气泡里的规则引用它）",
      all("--wx-link-on-self:" in block for block in ROOT_RE.findall(css)) and bool(self_link_rule),
      ([("--wx-link-on-self:" in block) for block in ROOT_RE.findall(css)], self_link_rule and self_link_rule.group(0)[:120]))

# ---------- 用户看得到的字符串里没有「收件箱」（现在叫「监控记录」；注释、文档字符串、标识符、inbox.db、/api/inbox* 不算） ----------
import ast as _ast
def ui_strings_with(word):
    """仓库根目录 *.py 的字符串字面量（f-string 的片段也算，文档字符串不算）和 app/*.swift 的双引号字符串里含 word 的，返回 ["文件:行号", ...]。"""
    hits, root = [], Path(PROJ)
    for f in sorted(root.glob("*.py")):
        tree = _ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
        docs = {id(n.body[0].value) for n in _ast.walk(tree) if isinstance(n, (_ast.Module, _ast.ClassDef, _ast.FunctionDef, _ast.AsyncFunctionDef))
                and n.body and isinstance(n.body[0], _ast.Expr) and isinstance(n.body[0].value, _ast.Constant) and isinstance(n.body[0].value.value, str)}
        hits += ["%s:%d" % (f.name, n.lineno) for n in _ast.walk(tree)
                 if isinstance(n, _ast.Constant) and isinstance(n.value, str) and id(n) not in docs and word in n.value]
    swift_str = _re.compile(r'"([^"\\\n]|\\.)*"')
    for f in sorted((root / "app").glob("*.swift")):
        for no, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            if not line.lstrip().startswith("//") and any(word in m.group(0) for m in swift_str.finditer(line)):
                hits.append("app/%s:%d" % (f.name, no))
    return hits
check("用户看得到的字符串里没有「收件箱」", not (hits := ui_strings_with("收件箱")), hits[:8])
seen = {h.split(":")[0] for h in ui_strings_with("密钥")}  # 扫描器自己别坏了：这个词两边都有字符串、也出现在文档字符串里（后者不该算）
check("……这个检查两边都认得出字符串（Python 的和 Swift 的都扫到了）", "app/WechatMonitor.swift" in seen and any(n.endswith(".py") for n in seen), sorted(seen))

# ---------- 设置文件位置：新目录 we-exporter；旧目录 wechat-cli-upload 有 config.json 就接着用（不搬数据）；都没有又没设 XDG 用项目里的 .local ----------
import weexporter_cli
NEW, OLD = ("we-exporter", "config.json"), ("wechat-cli-upload", "config.json")
def layout(*files, dirs=()):
    def make(b):
        for d in dirs:
            (b / d).mkdir(parents=True)
        for name in files:
            f = b.joinpath(*name)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("{}")
    return make
def config_in(make, xdg=True):
    """新的临时家目录 H，按 make 摆好 H/.config（b）；只在这一次调用里换掉 HOME / XDG_CONFIG_HOME，调完原样还原。"""
    H = tmpdir()
    b = H / ".config"
    make(b)
    saved = {k: os.environ.get(k) for k in ("HOME", "XDG_CONFIG_HOME")}
    os.environ["HOME"] = str(H)
    os.environ.pop("XDG_CONFIG_HOME", None)
    if xdg:
        os.environ["XDG_CONFIG_HOME"] = str(b)
    try:
        return weexporter_cli.default_config(), b
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
got, b = config_in(layout(NEW, OLD))
check("设置文件：新目录有 config.json 就用新目录", got == b.joinpath(*NEW), got)
got, b = config_in(layout(OLD))
check("设置文件：只有旧目录有 config.json 就继续用旧目录（不搬数据）", got == b.joinpath(*OLD), got)
got, b = config_in(layout())
check("设置文件：都没有、设了 XDG 时用新目录", got == b.joinpath(*NEW), got)
got, b = config_in(layout(), xdg=False)
check("设置文件：都没有、没设 XDG 时用项目里的 .local", got == Path(PROJ) / ".local" / "config.json", got)
got, b = config_in(layout(OLD, dirs=["we-exporter/links-before"]))
check("设置文件：新目录在但没有 config.json 时仍用旧目录", got == b.joinpath(*OLD), got)
got, b = config_in(layout(OLD), xdg=False)
check("设置文件：没设 XDG 时也认 ~/.config 下的旧目录", got == b.joinpath(*OLD), got)
# 控制台从不写 config.json：设了 XDG 时旧目录里只有收件箱、设置也算在用；没设 XDG 照旧只认 config.json
CONSOLE = [("wechat-cli-upload", "settings.json"), ("wechat-cli-upload", "inbox.db")]
got, b = config_in(layout(*CONSOLE))
check("设置文件：设了 XDG、旧目录有控制台数据没有 config.json 时仍用旧目录", got == b.joinpath(*OLD), got)
got, b = config_in(layout(*CONSOLE), xdg=False)
check("设置文件：没设 XDG、旧目录没有 config.json 时照旧用 .local", got == Path(PROJ) / ".local" / "config.json", got)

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
store = home / "cfg" / "we-exporter" / "links-before" / "群C.md"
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
