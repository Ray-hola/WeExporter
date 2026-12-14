"""拉取口单测：令牌鉴权（401 不透露发件流）、next（after / limit / 只给自己的批）、ack（through_seq / batch_ids、on_ack 回调、
16 KB 上限）、只有这两个接口、不发 CORS 头、启停。发件流用真的 Outbox、目的地用真的 DestinationStore（临时目录），记录全是造的。
请求经 socketpair 接到真的 Handler——和 test_console 一样不走回环 TCP（沙箱里连不上）；FeedServer.start / stop 只测绑定和解绑。

用法：.venv/bin/python tests/test_feed.py
"""
import contextlib, hashlib, io, json, os, socket, sqlite3, sys, threading, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, raises, tmpdir, summary

HOME = tmpdir()
os.environ["HOME"] = str(HOME)
os.environ["XDG_CONFIG_HOME"] = str(HOME / "config")

import wechat_feed as feed
from wechat_feed import FeedServer
from wechat_destinations import DestinationStore
from wechat_outbox import Outbox

SRC = "wechat-0123456789ab"
G = {"id": "g1", "name": "情报"}
T0 = 1_800_000_000.0

store = DestinationStore(tmpdir() / "destinations.json")
box = Outbox(tmpdir() / "outbox.db")


def new_pull(name):
    r = store.add({"name": name, "type": "pull"})
    return store.get(r["id"]), r["token"]


A, TA = new_pull("拉取甲")
B, TB = new_pull("拉取乙")
C, TC = new_pull("拉取丙")
D, TD = new_pull("拉取丁")  # 之后删掉
WH_REPLY = store.add({"name": "钩子", "type": "webhook", "url": "http://127.0.0.1:1/x", "content": "records"})


def rec(i, **kw):
    return {"id": f"g@chatroom:{i}", "timestamp": 1_700_000_000 + i, "type": "text", "text": f"第{i}条", **kw}


def put(dest, i):
    """给这个目的地的发件流放一批（一条记录），返回 batch_id。"""
    return box.enqueue(dest, G, [rec(i)], "live", SRC, T0)[0]


# 甲 3 批、乙 2 批，交错放，seq 不连着；丙 60 批；丁 1 批。记录 id 各不相同（batch_id 只看记录 id，同样的记录在不同目的地是同一个 batch_id）
a1, b1, a2, b2, a3 = put(A, 1), put(B, 101), put(A, 2), put(B, 102), put(A, 3)
c_all = [put(C, 200 + i) for i in range(60)]
put(D, 301)

# ---------- 起停 ----------
ACKS, BOOM = [], []


def on_ack(dest, ids):
    ACKS.append((dest["id"], list(ids)))
    if BOOM:
        raise RuntimeError("回调出错")


fs = FeedServer(box, store, "127.0.0.1", 0, on_ack=on_ack)
check("起之前 address 是 host:port", fs.address == "127.0.0.1:0", fs.address)
fs.start()
host, _, port = fs.address.rpartition(":")
check("起来后 address 是 127.0.0.1:真实端口", host == "127.0.0.1" and port.isdigit() and int(port) > 0 and fs.address == "127.0.0.1:" + port, fs.address)
PORT = int(port)
fs.start()
check("再 start 一次没事、还是那个口", fs.address == "127.0.0.1:%d" % PORT, fs.address)
clash = FeedServer(box, store, "127.0.0.1", PORT)
check("口被占着：start 抛 OSError", raises(clash.start, OSError), None)
clash.stop()  # 没起来的 stop 也没事
check("没起来的 FeedServer：stop 之后 address 还是填的 host:port", clash.address == "127.0.0.1:%d" % PORT, clash.address)
check("不是本机的地址：start 抛 OSError", raises(FeedServer(box, store, "203.0.113.1", 8766).start, OSError), None)
check("体上限 16 KB", feed.MAX_BODY == 16 * 1024, getattr(feed, "MAX_BODY", None))
check("起着的时候有一个后台线程跑服务", any(t.name == "weexporter-feed" and t.daemon for t in threading.enumerate()), None)

httpd = fs.httpd
Handler = httpd.RequestHandlerClass
LEFT = []  # 每个请求处理完时，有没有没读完的字节
ALL = []  # 每个回应的 (状态, 头)，最后统一查有没有 CORS 头
UNSET = object()


def serve_one(handler, sock, server):
    """像真的服务器那样：处理完这一个请求就关连接，对面才读得到 EOF（回应大于 socketpair 的缓冲时，要边读边写，不能等处理完再读）。"""
    try:
        handler(sock, ("test", 0), server)
    finally:
        sock.setblocking(False)
        try:
            LEFT.append(bool(sock.recv(1, socket.MSG_PEEK)))  # 回应完了，请求里还有没读的字节吗（有的话关连接会让真 TCP 重置对方）
        except OSError:
            LEFT.append(False)
        sock.close()


def call(method, path, body=None, token=None, headers=None, length=UNSET, raw=None, handler=None, server=None):
    """经 socketpair 发一个请求给真 Handler。POST 默认带 Content-Length；length=None 不带，给数字就按这个数声明。返回 (状态, 头, 体字节)。"""
    a, b = socket.socketpair()
    a.settimeout(20)  # 万一哪里写错了，别让测试挂住
    t = threading.Thread(target=serve_one, args=(handler or Handler, b, server or httpd))
    t.start()
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
    head = "%s %s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\n" % (method, path, PORT)
    if token is not None:
        head += "Authorization: Bearer %s\r\n" % token
    for k, v in (headers or {}).items():
        head += "%s: %s\r\n" % (k, v)
    if length is UNSET:
        length = len(data) if method == "POST" else None
    if length is not None:
        head += "Content-Length: %d\r\n" % length
    try:
        a.sendall(head.encode() + b"\r\n" + data)
    except OSError:  # 服务端不读体就回了、关了连接：回应还在缓冲里，照样读
        pass
    out = b""
    while chunk := a.recv(65536):
        out += chunk
    t.join()
    a.close()
    top, _, content = out.partition(b"\r\n\r\n")
    lines = top.decode("latin-1").split("\r\n")
    hdrs = {k.lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
    status = int(lines[0].split(" ", 2)[1])
    ALL.append((method, path, status, hdrs))
    return status, hdrs, content


def get(path, token=None, **kw):
    s, h, c = call("GET", path, token=token, **kw)
    return s, json.loads(c)


def post(path, body=None, token=None, **kw):
    s, h, c = call("POST", path, body, token=token, **kw)
    return s, json.loads(c)


NEXT = "/v1/feed/next"
ACK = "/v1/feed/ack"
BAD = {"error": "令牌不对"}

# ---------- 鉴权 ----------
check("没带令牌：401 令牌不对", get(NEXT) == (401, BAD), get(NEXT))
check("令牌不对：401，和没带令牌一模一样（不透露有没有这个发件流）", get(NEXT, "x" * 43) == (401, BAD))
check("别的类目的地的凭据不算：webhook 的签名密钥当令牌 → 401", get(NEXT, WH_REPLY["secret"]) == (401, BAD))
check("令牌的哈希、控制台令牌之类也不行", get(NEXT, hashlib.sha256(TA.encode()).hexdigest()) == (401, BAD)
      and get(NEXT, headers={"X-Console-Token": TA}) == (401, BAD)
      and get(NEXT + "?token=" + TA) == (401, BAD))
check("Authorization 不是 Bearer / 没有令牌：401",
      get(NEXT, headers={"Authorization": "Basic " + TA}) == (401, BAD) and get(NEXT, headers={"Authorization": "Bearer"}) == (401, BAD)
      and get(NEXT, headers={"Authorization": "Bearer "}) == (401, BAD) and get(NEXT, headers={"Authorization": TA}) == (401, BAD))
check("Bearer 大小写不论", get(NEXT, headers={"Authorization": "bearer " + TA})[0] == 200)
s, h, c = call("GET", NEXT)
check("401 回应：JSON、不缓存", s == 401 and h["content-type"] == "application/json; charset=utf-8" and h["cache-control"] == "no-store"
      and int(h["content-length"]) == len(c), h)
check("坏令牌 + 坏体 / 大体：还是先 401", post(ACK, raw="{坏的".encode(), token="x" * 43) == (401, BAD)
      and post(ACK, raw=b" " * 17000, token="x" * 43) == (401, BAD) and post(ACK, {"through_seq": 1}) == (401, BAD))
s, h, c = call("POST", ACK, raw=b" " * 17000, token="x" * 43)
check("401 的请求体也读掉了再回（不然关连接时对方被重置，收不到 401）", s == 401 and LEFT[-1] is False, (s, LEFT[-1]))
check("坏令牌 + 坏参数：401 而不是 400", get(NEXT + "?after=abc", "x" * 43) == (401, BAD))

# ---------- next ----------
s, d = get(NEXT, TA)
check("对的令牌：200，取到自己的批（和直接问发件流一致）", s == 200 and d == box.feed_next(A["id"], 0, 50)
      and [b["batch_id"] for b in d["batches"]] == [a1, a2, a3] and d["has_more"] is False
      and d["next_after"] == d["batches"][-1]["seq"], (s, d))
check("取不到别的目的地的批", {b["batch_id"] for b in d["batches"]}.isdisjoint({b1, b2}) and all(b["group"] == G for b in d["batches"]))
s, d = get(NEXT, TB)
check("乙的令牌取到乙的批", s == 200 and [b["batch_id"] for b in d["batches"]] == [b1, b2], d)
check("信封原样、中文不转义", get(NEXT, TA)[1]["batches"][0]["records"][0]["text"] == "第1条"
      and b"\xe7\xac\xac1\xe6\x9d\xa1" in call("GET", NEXT, token=TA)[2])
full = get(NEXT, TA)[1]
s, d = get(NEXT + "?limit=1", TA)
check("limit=1：一批，has_more，next_after 是这批的 seq", s == 200 and [b["batch_id"] for b in d["batches"]] == [a1] and d["has_more"] is True
      and d["next_after"] == full["batches"][0]["seq"], d)
s, d2 = get(NEXT + "?after=%d" % d["next_after"], TA)
check("after 生效：只给 seq 更大的", s == 200 and [b["batch_id"] for b in d2["batches"]] == [a2, a3] and d2["has_more"] is False, d2)
check("after 在最后一批之后：空，next_after 原样给回", get(NEXT + "?after=%d" % full["next_after"], TA)[1]
      == {"batches": [], "next_after": full["next_after"], "has_more": False})
check("after 和 limit 一起用", get(NEXT + "?after=%d&limit=1" % d["next_after"], TA)[1]["batches"][0]["batch_id"] == a2)
s, d = get(NEXT + "?limit=999", TC)
check("limit=999 最多 50 批、还有更多", s == 200 and len(d["batches"]) == 50 and d["has_more"] is True
      and [b["batch_id"] for b in d["batches"]] == c_all[:50] and d["next_after"] == d["batches"][-1]["seq"], (s, len(d["batches"])))
s, d = get(NEXT + "?limit=50&after=%d" % d["next_after"], TC)
check("接着取到最后", [b["batch_id"] for b in d["batches"]] == c_all[50:] and d["has_more"] is False, d["has_more"])
check("limit=3 就 3 批", len(get(NEXT + "?limit=3", TC)[1]["batches"]) == 3)
check("不给 limit：最多 50 批", len(get(NEXT, TC)[1]["batches"]) == 50)
check("after / limit 带前导空格之类的也只认整数", all(get(NEXT + "?" + q, TA)[0] == 400 for q in ("after=%201", "limit=1.5", "limit=%2B1", "after=1e3")), None)
for q in ("after=abc", "after=-1", "after=", "limit=abc", "limit=0", "limit=-3", "limit=", "after=99999999999999999999", "limit=99999999999999999999", "after=1.5"):
    check("参数不对 400（%s）" % q, get(NEXT + "?" + q, TA)[0] == 400 and "error" in get(NEXT + "?" + q, TA)[1], get(NEXT + "?" + q, TA))
check("after 在 SQLite 整数范围内的最大值可以", get(NEXT + "?after=%d" % (2 ** 63 - 1), TA)[0] == 200)
check("没确认的重复取：同样的 batch_id、同样的 seq", [b["batch_id"] for b in get(NEXT, TA)[1]["batches"]] == [a1, a2, a3]
      and get(NEXT, TA)[1] == get(NEXT, TA)[1])

# ---------- ack ----------
seqs = {b["batch_id"]: b["seq"] for b in get(NEXT, TA)[1]["batches"]}
s, d = post(ACK, {"through_seq": seqs[a2]}, TA)
check("ack through_seq：200 {acked: 这次确认的批数}", (s, d) == (200, {"acked": 2}), (s, d))
check("on_ack 收到是哪个目的地、这次确认的 batch_id（按 seq）", ACKS == [(A["id"], [a1, a2])], ACKS)
check("确认过的不再给，没确认的还在", [b["batch_id"] for b in get(NEXT, TA)[1]["batches"]] == [a3])
check("别的目的地的批不受影响", [b["batch_id"] for b in get(NEXT, TB)[1]["batches"]] == [b1, b2])
check("再确认同样的：acked 0，不再调 on_ack", post(ACK, {"through_seq": seqs[a2]}, TA) == (200, {"acked": 0}) and len(ACKS) == 1, ACKS)
s, d = post(ACK, {"batch_ids": [a3, b1, "没有这一批", a3]}, TA)
check("ack batch_ids：只确认自己的、列出的；别人的、不存在的不算", (s, d) == (200, {"acked": 1}) and ACKS[-1] == (A["id"], [a3])
      and [b["batch_id"] for b in get(NEXT, TB)[1]["batches"]] == [b1, b2] and get(NEXT, TA)[1]["batches"] == [], (s, d, ACKS))
check("全确认完：next 是空的", get(NEXT, TA)[1] == {"batches": [], "next_after": 0, "has_more": False}, get(NEXT, TA)[1])
n = len(ACKS)
check("through_seq 给得很大：只确认自己的，别的目的地的批不动", post(ACK, {"through_seq": 10 ** 6}, TD)[1] == {"acked": 1} and len(ACKS) == n + 1
      and post(ACK, {"through_seq": 10 ** 6}, TD)[1] == {"acked": 0} and [b["batch_id"] for b in get(NEXT, TB)[1]["batches"]] == [b1, b2])
check("空的 batch_ids：acked 0，不调 on_ack", post(ACK, {"batch_ids": []}, TB) == (200, {"acked": 0}) and len(ACKS) == n + 1)
check("through_seq 取 0 也行（没有 seq ≤ 0 的）", post(ACK, {"through_seq": 0}, TB) == (200, {"acked": 0}))
check("through_seq 取 SQLite 整数上限也行", post(ACK, {"through_seq": 2 ** 63 - 1}, TA) == (200, {"acked": 0}))
check("体的 Content-Type 随便（curl -d 默认是表单类型）", post(ACK, {"batch_ids": []}, TB, headers={"Content-Type": "application/x-www-form-urlencoded"}) == (200, {"acked": 0})
      and post(ACK, {"batch_ids": []}, TB, headers={"Content-Type": "text/plain"}) == (200, {"acked": 0}))

BOOM.append(1)
s, d = post(ACK, {"batch_ids": [b1]}, TB)
check("on_ack 抛异常：照样 200、照样确认", (s, d) == (200, {"acked": 1}) and ACKS[-1] == (B["id"], [b1])
      and [b["batch_id"] for b in get(NEXT, TB)[1]["batches"]] == [b2], (s, d))
BOOM.clear()

plain = FeedServer(box, store, "127.0.0.1", 0)  # 不给 on_ack
plain.start()
s, h, c = call("POST", ACK, {"batch_ids": [b2]}, token=TB, handler=plain.httpd.RequestHandlerClass, server=plain.httpd)
check("on_ack 可以不给", s == 200 and json.loads(c) == {"acked": 1}, (s, c))
plain.stop()

# 体：坏的、缺的、两样都给的、类型不对的
for label, body in (("坏 JSON", "{坏的".encode()), ("空体", b""), ("不是对象（数组）", b"[1]"), ("不是对象（数字）", b"1"), ("null", b"null"),
                    ("没给任何一样", b"{}"), ("两样都给（二选一）", b'{"through_seq": 1, "batch_ids": []}'),
                    ("through_seq 是字符串", b'{"through_seq": "1"}'), ("through_seq 是布尔", b'{"through_seq": true}'),
                    ("through_seq 是小数", b'{"through_seq": 1.5}'), ("through_seq 是负数", b'{"through_seq": -1}'),
                    ("through_seq 超出整数范围", b'{"through_seq": 9223372036854775808}'), ("through_seq 是 null", b'{"through_seq": null}'),
                    ("batch_ids 不是列表", b'{"batch_ids": "a"}'), ("batch_ids 里有非字符串", b'{"batch_ids": ["a", 1]}'),
                    ("batch_ids 是对象", b'{"batch_ids": {"a": 1}}'), ("batch_ids 是 null", b'{"batch_ids": null}'),
                    ("不是 UTF-8", b'{"batch_ids": ["\xff"]}')):
    s, d = post(ACK, raw=body, token=TA)
    check("ack 体不对 400：" + label, s == 400 and "error" in d, (s, d))
check("没写 Content-Length：400", post(ACK, {"batch_ids": []}, TA, length=None)[0] == 400)
check("Content-Length 不是数字：400", all(call("POST", ACK, token=TA, headers={"Content-Length": v}, length=None)[0] == 400
      for v in ("abc", "-1", "1.5", "")), None)

# 体上限 16 KB：刚好 16384 字节可以，多一个字节 413
PAD = lambda n: b'{"batch_ids": []}' + b" " * (n - len(b'{"batch_ids": []}'))
check("体刚好 16 KB：200", post(ACK, raw=PAD(16384), token=TA) == (200, {"acked": 0}))
s, d = post(ACK, raw=PAD(16385), token=TA)
check("体 16 KB + 1：413", s == 413 and "error" in d, (s, d))
s, d = post(ACK, raw=b"x" * 17 * 1024, token=TA)
check("17 KB 的体：413", s == 413 and "error" in d, (s, d))
check("413 的体也读掉了再回（不然关连接时对方被重置，收不到 413）", LEFT[-1] is False, LEFT[-1])
s, h, c = call("POST", ACK, token=TA, length=99_999_999)
check("声明了几十 MB、体没发：413，不去读它（不会卡住等）", s == 413 and "error" in json.loads(c), (s, c))
check("413 之后还能正常用", post(ACK, {"batch_ids": []}, TA) == (200, {"acked": 0}))

# ---------- 只有这两个接口 ----------
for method, path in (("GET", "/"), ("GET", "/api/state"), ("GET", "/index.html"), ("GET", "/app.js"), ("GET", "/api/destinations"),
                     ("GET", "/api/inbox"), ("POST", "/"), ("POST", "/api/settings"), ("POST", "/api/destinations"),
                     ("GET", "/v1/feed"), ("GET", "/v1/feed/"), ("GET", "/v1/feed/next/"), ("GET", "/v1/feed/ack"), ("POST", "/v1/feed/next"),
                     ("GET", "/V1/feed/next"), ("GET", "/v1/records/batches"), ("POST", "/v1/records/batches"), ("GET", "//feed/next"),
                     ("GET", "http://[::1/v1/feed/next")):
    for tok in (None, TA):
        s, h, c = call(method, path, token=tok)
        check("%s %s %s → 404" % (method, path, "（带令牌）" if tok else ""), s == 404 and "error" in json.loads(c), (s, c))
check("控制台令牌 / Origin 头也进不了控制台接口（404）", call("POST", "/api/settings", {"poll_sec": 10}, headers={"X-Console-Token": "x", "Origin": "http://127.0.0.1:%d" % PORT})[0] == 404)

# ---------- 不发 CORS 头 ----------
s, h, c = call("GET", NEXT, token=TA, headers={"Origin": "http://evil.example"})
check("带 Origin 的请求：回应里没有 Access-Control-*", s == 200 and not [k for k in h if k.startswith("access-control")], h)
s, h, c = call("OPTIONS", NEXT, headers={"Origin": "http://evil.example", "Access-Control-Request-Method": "GET",
                                          "Access-Control-Request-Headers": "authorization"})
check("预检请求：没有 Access-Control-Allow-Origin（浏览器跨域拿不到）", "access-control-allow-origin" not in h and s != 200, (s, h))
check("所有回应（200 / 400 / 401 / 404 / 413）都没有 CORS 头", ALL and {s for _, _, s, _ in ALL} >= {200, 400, 401, 404, 413}
      and not [(m, p) for m, p, s, h in ALL if any(k.startswith("access-control") for k in h)], sorted({s for _, _, s, _ in ALL}))

# ---------- 令牌不进输出 ----------
err = io.StringIO()
with contextlib.redirect_stderr(err), contextlib.redirect_stdout(err):
    call("GET", NEXT, token=TA)
    call("GET", NEXT, token="secret-wrong-token-xyz")
    call("POST", ACK, {"batch_ids": []}, token=TA)
check("请求日志里没有令牌（一行日志都不打）", err.getvalue() == "", err.getvalue())

# ---------- 令牌失效 ----------
store.delete(D["id"])
check("目的地删了，它的令牌立刻不好使", get(NEXT, TD) == (401, BAD) and post(ACK, {"through_seq": 1}, TD) == (401, BAD))

# ---------- 出意外：回通用的 500，不露细节 ----------
def broken(*a, **kw):
    raise sqlite3.OperationalError("unable to open database file /secret/path")


box.feed_next, box.ack = broken, broken
s, h, c = call("GET", NEXT, token=TA)
s2, h2, c2 = call("POST", ACK, {"through_seq": 1}, token=TA)
check("发件流读写出错：500 JSON，不带异常细节和路径", s == 500 and s2 == 500 and b"secret" not in c + c2 and b"sqlite" not in (c + c2).lower()
      and "error" in json.loads(c) and "error" in json.loads(c2), (s, c, s2, c2))
del box.feed_next, box.ack
check("恢复之后照常", get(NEXT, TB)[0] == 200)

# ---------- FS1：并发连接上限、请求总时限（没令牌的慢连接不能耗光控制台进程的文件描述符） ----------
check("FS1：同时最多 16 个连接、认出令牌之前最多 10 秒", (feed.MAX_CONN, feed.REQUEST_SEC) == (16, 10), (getattr(feed, "MAX_CONN", None), getattr(feed, "REQUEST_SEC", None)))
capped = FeedServer(box, store, "127.0.0.1", 0)
capped.start()
hd = capped.httpd
pairs = [socket.socketpair() for _ in range(18)]
oks = [hd.verify_request(b, ("10.0.0.66", 1)) for _, b in pairs[:17]]
check("FS1：第 17 个连接直接拒（verify_request 不阻塞）", oks == [True] * 16 + [False], oks)
hd.shutdown_request(pairs[16][1])  # 拒掉的那个由 socketserver 关掉：不算占名额，也不出错
check("FS1：关掉拒掉的那个不多放名额", hd.verify_request(pairs[17][1], ("10.0.0.66", 1)) is False)
hd.shutdown_request(pairs[17][1])
hd.shutdown_request(pairs[0][1])
extra = socket.socketpair()
check("FS1：处理完一个（shutdown_request）放回一个名额", hd.verify_request(extra[1], ("10.0.0.66", 1)) is True
      and hd.verify_request(socket.socketpair()[1], ("10.0.0.66", 1)) is False)
for _, b in pairs[1:16] + [extra]:
    hd.shutdown_request(b)
check("FS1：都处理完了名额全回来", all(hd.verify_request(b, ("x", 0)) for _, b in [socket.socketpair() for _ in range(16)]))
err = io.StringIO()
with contextlib.redirect_stderr(err):
    try:
        raise BrokenPipeError(32, "Broken pipe")
    except BrokenPipeError:
        hd.handle_error(None, ("10.0.0.66", 1))
check("FS1：处理请求出了没接住的错，服务器也不往 stderr 打 traceback", err.getvalue() == "", err.getvalue()[:200])
capped.stop()

real_sec = feed.REQUEST_SEC
feed.REQUEST_SEC = 1
try:
    a, b = socket.socketpair()
    done = threading.Event()
    raised = []

    def slow_serve():
        try:
            Handler(b, ("10.0.0.66", 4444), httpd)
        except Exception as e:  # noqa: BLE001
            raised.append(type(e).__name__)
        finally:
            done.set()

    began = time.monotonic()
    threading.Thread(target=slow_serve, daemon=True).start()
    for ch in b"GET /v1/feed/next HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer ":
        try:
            a.send(bytes([ch]))
        except OSError:
            break
        if done.wait(0.25):
            break
    spent = time.monotonic() - began
    check("FS1：慢慢滴请求头（每 0.25 秒一个字节，单次读永远不超时）：到总时限就断开，不一直占着线程和文件描述符",
          done.wait(2) and spent < 2.5, round(spent, 2))
    check("FS1：断开后处理器安静地结束（不抛出去：真的服务器会把它打成一段 traceback）", raised == [], raised)
    a.close()
    # 认出令牌之后不再按总时限断：大的回应（50 批 × 1 MB）在慢的链路上要写一阵子
    real_next = box.feed_next

    def slow_next(*args, **kw):
        time.sleep(1.5)
        return real_next(*args, **kw)

    box.feed_next = slow_next
    try:
        s, h, c = call("GET", NEXT, token=TB)
    finally:
        del box.feed_next
    check("FS1：令牌对了之后就不受总时限限制（回应慢也照样给完）", s == 200 and "batches" in json.loads(c), (s, c[:100]))
finally:
    feed.REQUEST_SEC = real_sec

# ---------- 停 ----------
fs.stop()
check("stop 之后没有服务线程了", not any(t.name == "weexporter-feed" for t in threading.enumerate()), None)
again = FeedServer(box, store, "127.0.0.1", PORT)
again.start()
check("stop 之后端口放开了：同一个口能再起", again.address == "127.0.0.1:%d" % PORT, again.address)
again.stop()
again.stop()
fs.stop()
check("stop 可以重复调", True)
fs.start()
check("stop 之后同一个对象能再 start（拿到新的端口）", fs.address.startswith("127.0.0.1:") and int(fs.address.rpartition(":")[2]) > 0, fs.address)
fs.stop()

summary()
