"""微信 app 模块单测（wechat_wxapp）：已装版本、版本比较、官网版本、签名、下载、安装包校验、进程、账号目录、退出和打开。

全用假的：临时目录里造 WeChat.app 和家目录，假 run（子进程）、假 fetch（联网）；HOME 指临时目录。
不碰真的 /Applications/WeChat.app，不跑真的 osascript / pgrep / codesign / hdiutil，不联网。

用法：.venv/bin/python tests/test_wxapp.py
"""
import http.client, io, os, plistlib, subprocess, sys, urllib.error, urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, raises, tmpdir, summary

HOME = tmpdir()
os.environ.update({"HOME": str(HOME), "XDG_CONFIG_HOME": str(HOME / ".config")})  # 要在导入模块之前设

import wechat_wxapp as wx

DMG = "https://dldir1v6.qq.com/weixin/Universal/Mac/WeChatMac_4.2.1.dmg"
PAGE = f'<html><a class="btn" href="{DMG}">下载</a></html>'


# —— 假的东西 ——
def done(out="", err="", code=0):
    return subprocess.CompletedProcess([], code, out, err)


class Run:
    """假的 subprocess.run：命令行里含 needle 的第一条规则生效；结果可以是 CompletedProcess、异常，或每次调用才算的函数。
    没安排的命令直接报错，免得漏到真命令上。"""
    def __init__(self, *rules):
        self.rules, self.calls = list(rules), []

    def __call__(self, argv, **kw):
        line = " ".join(argv)
        self.calls.append(line)
        for needle, reply in self.rules:
            if needle in line:
                reply = reply() if callable(reply) else reply
                if isinstance(reply, BaseException):
                    raise reply
                return reply
        raise AssertionError("没安排的命令：" + line)

    def ran(self, needle):
        return any(needle in c for c in self.calls)


class Resp:
    """假的响应：read 依次吐 chunks（遇到异常就抛），读完是空字节串；headers 是普通字典。"""
    def __init__(self, chunks=(), headers=None):
        self.chunks, self.headers = list(chunks), headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n=-1):
        if not self.chunks:
            return b""
        chunk = self.chunks.pop(0)
        if isinstance(chunk, BaseException):
            raise chunk
        return chunk


def make_app(root, version="4.1.11", bundle="com.tencent.xinWeChat"):
    """root 下造一个只有 Info.plist 的 WeChat.app。"""
    app = Path(root) / "WeChat.app"
    (app / "Contents").mkdir(parents=True)
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(
        {"CFBundleShortVersionString": version, "CFBundleIdentifier": bundle, "CFBundleVersion": "36000"}))
    return app


def failure(fn):
    """fn() 抛 PackageError → (check, 消息)；没抛 → (None, "")。"""
    try:
        fn()
    except wx.PackageError as e:
        return e.check, str(e)
    return None, ""


# —— 常量 ——
check("固定值", wx.APP == Path("/Applications/WeChat.app") and wx.BUNDLE_ID == "com.tencent.xinWeChat" and wx.TEAM_ID == "5A4RE8SF68"
      and wx.OFFICIAL_PAGE == "https://mac.weixin.qq.com/")
check("系统设置页", wx.PANES == {"disk": "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
                                "appmgmt": "x-apple.systempreferences:com.apple.preference.security?Privacy_AppBundles"}, wx.PANES)
check("下载链接只认腾讯下载站的 https", wx.DMG_LINK.search(PAGE).group(1) == "4.2.1"
      and wx.DMG_LINK.search("https://evil.example/weixin/Universal/Mac/WeChatMac_4.2.1.dmg") is None
      and wx.DMG_LINK.search("http://dldir1v6.qq.com/weixin/Universal/Mac/WeChatMac_4.2.1.dmg") is None)
check("PackageError 带 check 和消息；不给消息也有一句话说旧微信没动",
      wx.PackageError("team", "不是腾讯签名").check == "team" and str(wx.PackageError("team", "不是腾讯签名")) == "不是腾讯签名"
      and "没动" in str(wx.PackageError("size")) and wx.PackageError(check="size").check == "size")

# —— files_dir：每次按当时的家目录算 ——
check("files_dir 在家目录的微信容器里", wx.files_dir() == HOME / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files", wx.files_dir())
other = tmpdir()
os.environ["HOME"] = str(other)
check("files_dir 不是导入时算死的", wx.files_dir() == other / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files", wx.files_dir())
os.environ["HOME"] = str(HOME)

# —— installed ——
root = tmpdir()
app = make_app(root)
check("installed 读 Info.plist", wx.installed(app) == {"version": "4.1.11", "bundle_id": "com.tencent.xinWeChat"}, wx.installed(app))
check("installed：没有这个 app → None", wx.installed(root / "没有.app") is None)
broken = root / "坏.app"
(broken / "Contents").mkdir(parents=True)
(broken / "Contents" / "Info.plist").write_text("这不是 plist", encoding="utf-8")
check("installed：plist 读不出来 → None", wx.installed(broken) is None)
(broken / "Contents" / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "x"}))
check("installed：没有版本号 → None", wx.installed(broken) is None)

# —— older：逐段数字比，短的补 0 ——
check("older：旧的 True", wx.older("4.1.11", "4.2.1") and wx.older("4.2.0", "4.2.1") and wx.older("4.9", "4.10"))
check("older：一样（补 0）、装了比官网新的（测试版）都是 False",
      not wx.older("4.2", "4.2.0") and not wx.older("4.2.0", "4.2") and not wx.older("4.2.1", "4.2.1")
      and not wx.older("4.2.2", "4.2.1") and not wx.older("4.10", "4.9") and not wx.older("5.0", "4.9.9"))
check("older：带后缀的版本号照数字段比", wx.older("4.2.1-beta", "4.2.2") and not wx.older("4.2.1-beta", "4.2.1"))


# —— official_latest ——
def official_fetch(page=PAGE, length="523594295", fail=None):
    """假 fetch(url, method, timeout)：GET 回页面，HEAD 回 Content-Length；fail 是 "GET" / "HEAD" 时那一步抛 OSError。"""
    calls = []

    def fetch(url, method="GET", timeout=20):
        calls.append((url, method, timeout))
        if fail == method:
            raise OSError("断网")
        if method == "HEAD":
            return Resp(headers={"Content-Length": length} if length is not None else {})
        return Resp([page.encode("utf-8")])
    fetch.calls = calls
    return fetch


f = official_fetch()
check("official_latest：页面里的链接 + HEAD 的大小", wx.official_latest(f) == {"version": "4.2.1", "url": DMG, "size": 523594295}, wx.official_latest(official_fetch()))
check("official_latest：先取官网页（20 秒），再对链接发 HEAD", f.calls == [("https://mac.weixin.qq.com/", "GET", 20), (DMG, "HEAD", 20)], f.calls)
two = PAGE + '<a href="https://dldir1v6.qq.com/weixin/Universal/Mac/WeChatMac_4.1.0.dmg">旧版</a>'
check("official_latest：取第一个链接", wx.official_latest(official_fetch(two))["version"] == "4.2.1")
f = official_fetch("<html>改版了，没有下载链接</html>")
check("official_latest：页面里没有链接 → None，也不发 HEAD", wx.official_latest(f) is None and [c[1] for c in f.calls] == ["GET"], f.calls)
other_host = '<a href="https://evil.example/weixin/Universal/Mac/WeChatMac_9.9.9.dmg">x</a>'
check("official_latest：别的主机的链接不认", wx.official_latest(official_fetch(other_host)) is None)
check("official_latest：取页面失败 → None", wx.official_latest(official_fetch(fail="GET")) is None)
check("official_latest：HEAD 失败 → None", wx.official_latest(official_fetch(fail="HEAD")) is None)
check("official_latest：没有 Content-Length / 不是数字 / 是 0 → None",
      wx.official_latest(official_fetch(length=None)) is None and wx.official_latest(official_fetch(length="很大")) is None
      and wx.official_latest(official_fetch(length="0")) is None)
check("official_latest：连接中途断开（http.client 的异常）→ None",
      wx.official_latest(lambda url, method="GET", timeout=20: Resp([http.client.IncompleteRead(b"x")])) is None)


# —— signature ——
ADHOC = "Executable=/x\nIdentifier=com.tencent.xinWeChat\nCodeDirectory v=20400 flags=0x2(adhoc)\nSignature=adhoc\nTeamIdentifier=not set\n"
TENCENT = "Identifier=com.tencent.xinWeChat\nAuthority=Developer ID Application: Tencent (5A4RE8SF68)\nTeamIdentifier=5A4RE8SF68\n"
ENT = ('<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>{}</dict></plist>\n')
TASK_ALLOW = ENT.format("<key>com.apple.security.get-task-allow</key><true/>")
NO_ENT = ENT.format("<key>com.apple.security.cs.disable-library-validation</key><true/>")
run = Run(("-dv", done(err=ADHOC)), ("--entitlements", done(out=TASK_ALLOW)))
check("signature：ad-hoc、带 get-task-allow", wx.signature(app, run) == {"team": None, "adhoc": True, "task_allow": True}, wx.signature(app, run))
check("signature：用 codesign -dv 和 -d --entitlements - --xml", run.ran(f"codesign -dv {app}") and run.ran(f"codesign -d --entitlements - --xml {app}"), run.calls)
run = Run(("-dv", done(err=TENCENT)), ("--entitlements", done(out=NO_ENT)))
check("signature：腾讯签名、没有 get-task-allow", wx.signature(app, run) == {"team": "5A4RE8SF68", "adhoc": False, "task_allow": False}, wx.signature(app, run))
run = Run(("-dv", done(err=TENCENT)), ("--entitlements", done(out=ENT.format("<key>com.apple.security.get-task-allow</key><false/>"))))
check("signature：get-task-allow 是 false 不算", wx.signature(app, run)["task_allow"] is False)
run = Run(("-dv", done(err="没有这个 app", code=1)), ("--entitlements", done(code=1)))
check("signature：codesign 报错（没装、没签）→ 都是空", wx.signature(app, run) == {"team": None, "adhoc": False, "task_allow": False}, wx.signature(app, run))
run = Run(("codesign", FileNotFoundError("codesign")))
check("signature：起不来 codesign 也不抛", wx.signature(app, run) == {"team": None, "adhoc": False, "task_allow": False})


# —— download ——
def downloads(chunks, headers=None):
    calls = []

    def fetch(url, method="GET", timeout=20):
        calls.append((url, method, timeout))
        return Resp(chunks, headers)
    fetch.calls = calls
    return fetch


d = tmpdir()
dest = d / "WeChatMac_4.2.1.dmg"
part = d / "WeChatMac_4.2.1.dmg.part"
seen = []
f = downloads([b"a" * 40, b"b" * 60])
got = wx.download(DMG, dest, 100, lambda n, total: seen.append((n, total)), f)
check("download：正常 → 文件在、大小对、没有 .part", got == dest and dest.read_bytes() == b"a" * 40 + b"b" * 60 and not part.exists(), got)
check("download：每块调 progress，最后一次是 (size, size)", seen == [(40, 100), (100, 100)], seen)
check("download：GET 这个链接，每块 60 秒超时", f.calls == [(DMG, "GET", 60)], f.calls)

d = tmpdir()
dest, part, seen = d / "a.dmg", d / "a.dmg.part", []
f = downloads([b"a" * 10, b"b" * 10, OSError("断网")])
c, msg = failure(lambda: wx.download(DMG, dest, 100, lambda n, t: seen.append(n), f))
check("download：中途断网 → check download，dest 和 .part 都不在", c == "download" and not dest.exists() and not part.exists(), (c, msg))
check("download：消息说明下载失败、旧微信没动；断前的进度调过", "下载失败" in msg and "没动" in msg and seen == [10, 20], (msg, seen))
c, msg = failure(lambda: wx.download(DMG, dest, 100, lambda n, t: None, downloads([b"a", http.client.IncompleteRead(b"a")])))
check("download：连接被服务器掐断（http.client 的异常）也是 download", c == "download" and not part.exists(), (c, msg))
c, msg = failure(lambda: wx.download(DMG, dest, 100, lambda n, t: None, downloads([b"a" * 10, b"b" * 5])))
check("download：总字节数比 size 少 → check size，文件和 .part 都不在", c == "size" and not dest.exists() and not part.exists() and "没动" in msg, (c, msg))
c, msg = failure(lambda: wx.download(DMG, dest, 20, lambda n, t: None, downloads([b"a" * 30])))
check("download：比 size 多 → check size，也删掉", c == "size" and not dest.exists() and not part.exists(), (c, msg))
blocker = d / "是个文件"
blocker.write_bytes(b"x")
c, msg = failure(lambda: wx.download(DMG, blocker / "sub" / "a.dmg", 10, lambda n, t: None, downloads([b"a" * 10])))
check("download：目标目录建不出来（磁盘、权限问题）→ check download", c == "download", (c, msg))


def cancel(n, total):
    raise RuntimeError("取消")


check("download：progress 抛异常（取消）→ 原样抛出，半截文件也删掉",
      raises(lambda: wx.download(DMG, dest, 100, cancel, downloads([b"a" * 10, b"b" * 90])), RuntimeError, "取消") and not part.exists() and not dest.exists())
sub = tmpdir() / "不存在的" / "downloads"
check("download：目标目录不存在会建", wx.download(DMG, sub / "a.dmg", 3, lambda n, t: None, downloads([b"abc"])) == sub / "a.dmg" and (sub / "a.dmg").read_bytes() == b"abc")


# —— verify_package ——
def package(version="4.2.1", bundle="com.tencent.xinWeChat", *, attach=0, plist=True, mounted=True, app_in=True,
            verify=0, team="5A4RE8SF68", adhoc=False, spctl=0):
    """造一个「已挂载」的安装包和对应的假 run。返回 (挂载点, run)。"""
    mount = tmpdir()
    if app_in:
        make_app(mount, version, bundle)
    ents = [{"dev-entry": "/dev/disk9"}] + ([{"dev-entry": "/dev/disk9s1", "mount-point": str(mount)}] if mounted else [])
    sig = ADHOC if adhoc else f"Identifier=com.tencent.xinWeChat\nTeamIdentifier={team}\n"
    run = Run(("hdiutil attach", done(out=plistlib.dumps({"system-entities": ents}).decode() if plist else "不是 plist", code=attach)),
              ("codesign --verify", done(err="坏了" if verify else "", code=verify)),
              ("codesign -dv", done(err=sig)),
              ("spctl", done(err="rejected" if spctl else "accepted", code=spctl)),
              ("hdiutil detach", done()))
    return mount, run


dmg = tmpdir() / "WeChatMac_4.2.1.dmg"
mount, run = package()
got = wx.verify_package(dmg, "4.2.1", run)
check("verify_package：全过 → 返回挂载点（里面有 WeChat.app），没调 detach", got == mount and (got / "WeChat.app").is_dir() and not run.ran("hdiutil detach"), (got, run.calls))
check("verify_package：只读、不进 Finder 地挂载，要 plist；五项都查了",
      run.calls[0] == f"/usr/bin/hdiutil attach -nobrowse -readonly -plist {dmg}"
      and run.ran(f"codesign --verify --deep --strict {mount / 'WeChat.app'}") and run.ran(f"spctl --assess --type execute {mount / 'WeChat.app'}"), run.calls)

CASES = [
    ("bundle", dict(bundle="com.example.fake"), "不是微信"),
    ("bundle", dict(app_in=False), "WeChat.app"),
    ("version", dict(version="4.2.0"), "4.2.1"),
    ("signature", dict(verify=1), "签名"),
    ("team", dict(team="ABCDE12345"), "ABCDE12345"),
    ("team", dict(adhoc=True), "腾讯"),
    ("notarized", dict(spctl=3), "公证"),
]
for want, kw, word in CASES:
    mount, run = package(**kw)
    c, msg = failure(lambda: wx.verify_package(dmg, "4.2.1", run))
    check(f"verify_package：{kw} → check {want}，消息说明哪一项、旧微信没动", c == want and word in msg and "没动" in msg, (c, msg))
    check(f"verify_package：{want} 没过先卸载安装包（{mount}）", run.ran(f"hdiutil detach {mount}"), run.calls)

mount, run = package(attach=1)
c, msg = failure(lambda: wx.verify_package(dmg, "4.2.1", run))
check("verify_package：挂不上 → check mount（没挂上，不用卸载）", c == "mount" and "没动" in msg and not run.ran("hdiutil detach"), (c, msg, run.calls))
mount, run = package(plist=False)
check("verify_package：hdiutil 的输出不是 plist → check mount", failure(lambda: wx.verify_package(dmg, "4.2.1", run))[0] == "mount")
mount, run = package(mounted=False)
c, msg = failure(lambda: wx.verify_package(dmg, "4.2.1", run))
check("verify_package：挂上了但没有挂载点 → check mount，按设备卸载", c == "mount" and run.ran("hdiutil detach /dev/disk9"), (c, run.calls))
run = Run(("hdiutil attach", FileNotFoundError("hdiutil")))
check("verify_package：起不来 hdiutil → check mount，不抛别的", failure(lambda: wx.verify_package(dmg, "4.2.1", run))[0] == "mount")
mount, run = package(bundle="com.example.fake", verify=1, spctl=3, team="ABCDE12345")
check("verify_package：依次查，第一个没过的先报，后面的不再跑", failure(lambda: wx.verify_package(dmg, "4.2.1", run))[0] == "bundle"
      and not run.ran("codesign") and not run.ran("spctl"), run.calls)
mount, run = package(verify=1, spctl=3, team="ABCDE12345")
check("verify_package：签名没过就不查 Team ID 和公证", failure(lambda: wx.verify_package(dmg, "4.2.1", run))[0] == "signature" and not run.ran("spctl"), run.calls)
mount, run = package(version="4.2")
check("verify_package：版本 4.2 和 4.2.0 算同一个", wx.verify_package(dmg, "4.2.0", run) == mount)

# —— detach ——
run = Run(("hdiutil detach", done()))
wx.detach(Path("/Volumes/微信"), run)
check("detach：hdiutil detach 挂载点", run.calls == ["/usr/bin/hdiutil detach /Volumes/微信"], run.calls)
replies = iter([done(err="Resource busy", code=16), done()])
run = Run(("hdiutil detach", lambda: next(replies)))
wx.detach(Path("/Volumes/微信"), run)
check("detach：卸不掉（占着）就强制再来一次", run.calls == ["/usr/bin/hdiutil detach /Volumes/微信", "/usr/bin/hdiutil detach -force /Volumes/微信"], run.calls)
run = Run(("hdiutil detach", done(code=16)))
wx.detach(Path("/Volumes/微信"), run)
check("detach：强制也不行就算了，不抛", len(run.calls) == 2)

# —— running_pid、started_at ——
run = Run(("pgrep", done(out="4321\n")))
check("running_pid：pgrep -x WeChat", wx.running_pid(run) == 4321 and run.calls == ["/usr/bin/pgrep -x WeChat"], (wx.running_pid(run), run.calls))
check("running_pid：没在跑 → None", wx.running_pid(Run(("pgrep", done(code=1)))) is None)
check("running_pid：pgrep 起不来 → None", wx.running_pid(Run(("pgrep", FileNotFoundError("pgrep")))) is None)

NOW = 2_000_000.0
run = Run(("ps", done(out="01-02:03:04\n")))
got = wx.started_at(4321, run, lambda: NOW)
check("started_at：01-02:03:04 → now - 93784", got == NOW - 93784, got)
check("started_at：用 ps -o etime= -p <pid>", run.calls == ["/bin/ps -o etime= -p 4321"], run.calls)
check("started_at：05:06 → now - 306", wx.started_at(4321, Run(("ps", done(out="   05:06\n"))), lambda: NOW) == NOW - 306)
check("started_at：02:03:04（没有天）→ now - 7384", wx.started_at(1, Run(("ps", done(out="02:03:04\n"))), lambda: NOW) == NOW - 7384)
check("started_at：进程没了（ps 报错）→ 当成刚启动，写入检查自然不过", wx.started_at(1, Run(("ps", done(code=1))), lambda: NOW) == NOW)
check("started_at：认不出来的输出也当成刚启动", wx.started_at(1, Run(("ps", done(out="乱七八糟"))), lambda: NOW) == NOW)
check("started_at：默认用 time.time", abs(wx.started_at(1, Run(("ps", done(out="00:10\n")))) - (__import__("time").time() - 10)) < 5)


# —— current_account、written_since（Review Focus 1：两个账号，认这次登录的）——
def touch(path, mtime):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    os.utime(path, (mtime, mtime))


home = tmpdir()
os.environ["HOME"] = str(home)
files = wx.files_dir()
check("current_account：没有 xwechat_files → None；written_since(None) → False", wx.current_account() is None and wx.written_since(None, 0) is False)
touch(files / "wxid_old" / "db_storage" / "message" / "a.db", 1000)
touch(files / "wxid_new" / "db_storage" / "session" / "b.db", 2000)
touch(files / "all_users" / "login" / "latest.db", 3000)  # 没有 db_storage 的文件夹不是账号，再新也不算
check("current_account：db_storage 里最新写入的账号", wx.current_account() == files / "wxid_new", wx.current_account())
check("written_since：这个账号在那之后写过 → True，旧账号 → False",
      wx.written_since(files / "wxid_new", 1500) is True and wx.written_since(files / "wxid_old", 1500) is False)
check("written_since：时间在最新写入之后 → False", wx.written_since(files / "wxid_new", 2500) is False)
touch(files / "wxid_old" / "db_storage" / "message" / "a.db-wal", 4000)
check("current_account：旧账号后来写了就换成它（认的是谁最新，不是谁先建）", wx.current_account() == files / "wxid_old", wx.current_account())
(files / "wxid_empty" / "db_storage").mkdir(parents=True)
check("current_account：没有任何文件的账号不会盖过有写入的", wx.current_account() == files / "wxid_old")
only = tmpdir()
os.environ["HOME"] = str(only)
(wx.files_dir() / "wxid_only" / "db_storage").mkdir(parents=True)
check("current_account：只有一个空账号也认它；written_since 当然 False", wx.current_account() == wx.files_dir() / "wxid_only" and wx.written_since(wx.current_account(), 1) is False)
os.environ["HOME"] = str(home)
if os.geteuid() != 0:  # 没有「完全磁盘访问」读不了这个目录：不抛，当成没有
    files.chmod(0)
    try:
        check("current_account：目录读不了（没权限）→ None", wx.current_account() is None)
    finally:
        files.chmod(0o755)
os.environ["HOME"] = str(HOME)


# —— open_wechat、open_pane ——
run = Run(("open", done()))
wx.open_wechat(run)
check("open_wechat：open -b com.tencent.xinWeChat", run.calls == ["/usr/bin/open -b com.tencent.xinWeChat"], run.calls)
check("open_wechat：打不开 → OSError，带原因", raises(lambda: wx.open_wechat(Run(("open", done(err="Unable to find application", code=1)))), OSError, "Unable to find application"))
wx.open_pane("disk", run)
wx.open_pane("appmgmt", run)
check("open_pane：open 系统设置的那一页", run.calls[1:] == [f"/usr/bin/open {wx.PANES['disk']}", f"/usr/bin/open {wx.PANES['appmgmt']}"], run.calls)
check("open_pane：打不开 → OSError", raises(lambda: wx.open_pane("disk", Run(("open", done(code=1)))), OSError))

# —— quit_wechat ——
pgrep = iter([done(out="99\n"), done(out="99\n"), done(code=1)])
run = Run(("pgrep", lambda: next(pgrep)), ("osascript", done()))
check("quit_wechat：先有后无 → True", wx.quit_wechat(run, 5) is True)
check("quit_wechat：让微信自己退出（osascript tell application id … to quit），在 pgrep 看到它在跑之后",
      run.calls[0].endswith("pgrep -x WeChat") and run.calls[1] == '/usr/bin/osascript -e tell application id "com.tencent.xinWeChat" to quit', run.calls)
run = Run(("pgrep", done(out="99\n")), ("osascript", done()))
check("quit_wechat：一直在跑，wait 秒后 → False", wx.quit_wechat(run, 1) is False)
run = Run(("pgrep", done(code=1)))
check("quit_wechat：本来就没在跑 → True，不发 osascript（对没开的 app 说 quit 会把它启动）", wx.quit_wechat(run) is True and not run.ran("osascript"), run.calls)
pgrep = iter([done(out="99\n"), done(code=1)])
run = Run(("pgrep", lambda: next(pgrep)), ("osascript", done(err="execution error: Not authorized to send Apple events (-1743)", code=1)))
check("quit_wechat：osascript 报错也照样等进程（没退就 False，不抛）", wx.quit_wechat(run, 2) is True)

# —— 默认的 fetch：只连腾讯这两个主机（这几条不联网：请求在发出前就被拒了）——
check("默认 fetch：不是 https 不连", raises(lambda: wx._open("http://mac.weixin.qq.com/"), OSError))
check("默认 fetch：别的主机不连", raises(lambda: wx._open("https://example.com/"), OSError)
      and raises(lambda: wx._open("https://mac.weixin.qq.com@example.com/"), OSError)
      and raises(lambda: wx._open("https://dldir1v6.qq.com.example.com/x"), OSError))
handler = wx._Redirects()
req = urllib.request.Request(DMG)
resp = io.BytesIO()
check("跳转：跳到别的主机 → 拒绝（URLError，是 OSError），并关掉跳转的响应",
      raises(lambda: handler.redirect_request(req, resp, 302, "Found", {}, "https://example.com/x.dmg"), urllib.error.URLError, "拒绝") and resp.closed)
check("跳转：跳到 http 也拒绝", raises(lambda: handler.redirect_request(req, io.BytesIO(), 302, "Found", {}, "http://dldir1v6.qq.com/x.dmg"), OSError))
nxt = handler.redirect_request(req, None, 302, "Found", {}, "https://dldir1v6.qq.com/other/x.dmg")
check("跳转：跳到腾讯下载站 → 照跟", nxt is not None and nxt.full_url == "https://dldir1v6.qq.com/other/x.dmg", nxt)
nxt = handler.redirect_request(urllib.request.Request(wx.OFFICIAL_PAGE), None, 301, "Moved", {}, "https://dldir1v6.qq.com/y.dmg")
check("跳转：官网页跳到下载站也行", nxt is not None)

summary()
