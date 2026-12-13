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

fails = 0
def check(label, ok, got=None):
    global fails
    print(("PASS " if ok else "FAIL ") + label + ("" if ok else "  got=" + repr(got)))
    if not ok:
        fails += 1

def _raises(fn, exc):
    try:
        fn()
        return False
    except exc:
        return True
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
               "content": "messages", "bearer": "THEIR"})
A, A_SECRET = r["id"], r["secret"]
check("add webhook 返回 secret", bool(A_SECRET), r)
check("destinations.json 权限 600", oct(os.stat(store.path).st_mode & 0o777) == "0o600", oct(os.stat(store.path).st_mode))
pub = store.public()
check("public 不含 secret/bearer", "secret" not in json.dumps(pub) and "THEIR" not in json.dumps(pub), pub)
r2 = store.add({"name": "链接站", "type": "webhook", "url": "https://links.example/h", "content": "links"})
B_SECRET = r2["secret"]
r3 = store.add({"name": "前哨", "type": "qianshao", "gateway": "https://ingest.example.org", "content": "links", "password": "P" * 40})
check("add qianshao", store.public()[-1]["type"] == "qianshao", store.public()[-1])
check("qianshao 拒绝 messages 模式",
      _raises(lambda: store.add({"name": "x", "type": "qianshao", "gateway": "https://g.example", "content": "messages"}), dest.DestinationError), None)

session = {"chat": "群A", "username": "a@chatroom"}
msgs = [{"time": "2026-12-01 09:03", "sender": "张三", "text": "文章 https://mp.weixin.qq.com/s/abcDEF123", "raw": "[..] 张三: 文章 ..."}]
sent.clear(); gw_calls.clear()
results = store.deliver_all(session, msgs, STUB)
check("deliver 三个目的地各一次结果", len(results) == 3 and all(x["ok"] for x in results), results)
hook_a = next(x for x in sent if x["url"] == "https://bot.example/hook")
body_a = json.loads(hook_a["body"])
check("webhook messages 全文", body_a["messages"][0]["text"].startswith("文章") and body_a["session"]["username"] == "a@chatroom", body_a)
check("webhook 带 bearer", hook_a["headers"].get("authorization") == "Bearer THEIR", hook_a["headers"])
sig = "sha256=" + hmac.new(A_SECRET.encode(), hook_a["body"], hashlib.sha256).hexdigest()
check("webhook 签名可校验", hook_a["headers"].get("x-wechat-signature") == sig, hook_a["headers"])
hook_b = next(x for x in sent if x["url"] == "https://links.example/h")
body_b = json.loads(hook_b["body"])
check("webhook links 模式只发链接", body_b.get("links") == ["https://mp.weixin.qq.com/s/abcDEF123"] and "messages" not in body_b, body_b)
check("qianshao 收到链接批次", len(gw_calls) == 1 and gw_calls[0][2]["urls"] == ["https://mp.weixin.qq.com/s/abcDEF123"], gw_calls)

sent.clear()
store.delete(r2["id"])
check("delete 生效", len(store.public()) == 2, store.public())
tr = store.test(A, STUB)
check("test webhook 成功", tr["ok"] and sent and json.loads(sent[-1]["body"])["event"] == "wechat-test", tr)

# ---------- monitor ----------
def run_monitor_once(state_obj, watched, destinations):
    set_state(state_obj)
    st = tmpdir() / "monitor-state.json"
    m = monitor.Monitor(STUB, destinations, st)
    m.set_watched(watched)
    m._prime()
    return m

class RecordingStore:
    def __init__(self): self.calls = []; self.fail = False
    def deliver_all(self, session, messages, cli):
        self.calls.append((session["username"], [x["text"] for x in messages]))
        return [{"id": "d1", "name": "dest", "ok": not self.fail, "detail": "ok"}]

rec = RecordingStore()
state0 = {"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": 1000}],
          "history": {"群A": {"messages": []}}}
m = run_monitor_once(state0, ["a@chatroom"], rec)
check("prime 后高水位对齐 timestamp", m.marks["a@chatroom"]["ts"] == 1000, m.marks)
# 新消息到来：timestamp 前进到最新消息的时间，history 给出三条（含边界重叠的“旧”）
newest = monitor.line_time("2026-12-01 09:11")
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": newest}],
           "history": {"群A": {"messages": ["[2026-12-01 09:03] 张三: 旧", "[2026-12-01 09:10] 李四: 新1", "[2026-12-01 09:11] 王五: 新2"]}}})
# 把 mark 设到 09:05，使“旧”落在高水位之前
m.marks["a@chatroom"]["ts"] = monitor.line_time("2026-12-01 09:05")
m._tick()
check("tick 只发高水位之后的新消息", rec.calls and rec.calls[-1][1] == ["新1", "新2"], rec.calls)
check("stats 记已转发条数", m.stats["a@chatroom"]["forwarded"] == 2 and m.stats["a@chatroom"]["last"], m.stats)
before = len(rec.calls)
m._tick()  # session timestamp 未变 → 不应再投
check("无变化不再投递", len(rec.calls) == before, rec.calls)
# 失败时不推进高水位（下轮重试）
rec.fail = True
set_state({"sessions": [{"chat": "群A", "username": "a@chatroom", "is_group": True, "timestamp": monitor.line_time("2026-12-01 09:20")}],
           "history": {"群A": {"messages": ["[2026-12-01 09:20] 张三: 待重试"]}}})
m._tick()
rec.fail = False
m._tick()
check("失败后下轮重试同一条", rec.calls[-1][1] == ["待重试"], rec.calls[-1])
check("失败那轮不计数，重试成功只计一次", m.stats["a@chatroom"]["forwarded"] == 3, m.stats)
st = m.status()
check("status 带 poll_sec/stats/last_check", st["poll_sec"] == monitor.POLL_SEC and st["stats"]["a@chatroom"]["forwarded"] == 3
      and "last_check" in st and "started" in st, st)

# ---------- HTTP handler (socketpair) ----------
cfg = tmpdir() / "config.json"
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
s, d = http("POST", "/api/watch", {"usernames": ["a@chatroom"]}, csrf=TOKEN)
check("watch 保存", s == 200 and d["watched"] == ["a@chatroom"], d)
s, d = http("POST", "/api/watch", {"usernames": ["a@chatroom"]})
check("POST 无 CSRF 403", s == 403, (s, d))
s, d = http("POST", "/api/watch", {"usernames": ["x"]}, csrf=TOKEN, origin=False)
check("POST 错 Origin 403", s == 403, (s, d))
s, d = http("GET", "/api/sessions")
check("watch 持久化后标记", [x for x in d["sessions"] if x["username"] == "a@chatroom"][0]["watched"], d)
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
            {"name": "bot", "type": "webhook", "url": "https://b.example/h", "content": "messages"}, csrf=TOKEN)
check("destination-add 经 handler", s == 200 and d.get("secret"), d)
s, d = http("GET", "/api/destinations")
check("destinations GET", s == 200 and len(d["destinations"]) == 1, d)
s, d = http("GET", "/api/state")
check("state 带目的地列表（不含 secret）", len(d.get("destinations", [])) == 1 and "secret" not in json.dumps(d["destinations"]), d)
for asset in ("/", "/app.js", "/style.css", "/icon.svg"):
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
check("monitor-start（有 watched）", s == 200 and d["running"], d)
app.monitor.request_stop()
s, d = http("POST", "/api/nope", {}, csrf=TOKEN)
check("未知 action 404", s == 404, (s, d))
server.server_close()

# 端口被占（旧控制台没停）时要说清楚，不能报成笼统的「读取本地文件、钥匙串或连接关口失败」
busy = socket.socket()
busy.bind(("127.0.0.1", 0))
busy.listen()
out = subprocess.run([sys.executable, str(Path(PROJ) / "wechat-cli-upload"), "web", "--port", str(busy.getsockname()[1])],
                     capture_output=True, text=True, timeout=30, cwd=PROJ)
busy.close()
check("端口被占用时提示先停旧控制台", out.returncode == 1 and "已被占用" in out.stderr and "Ctrl+C" in out.stderr, out.stderr)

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
