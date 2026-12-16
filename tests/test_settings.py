"""全局设置单测：默认值、保存校验、读回、免打扰时段。不碰真实的「下载」目录。

用法：.venv/bin/python tests/test_settings.py
"""
import os, sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, raises, tmpdir, write_json, summary

HOME = tmpdir()
os.environ["HOME"] = str(HOME)  # 默认的存放位置在 ~/Downloads 下，保存时会建文件夹，指到临时目录

from wechat_settings import Settings, DEFAULTS, POLL_CHOICES, RETENTION_CHOICES

check("默认值逐字照抄", DEFAULTS == {"poll_sec": 30, "retention_days": 30, "archive_dir": "~/Downloads/微信消息",
      "channels_dir": "~/Downloads/视频号", "quiet": {"on": False, "from": "23:00", "to": "08:00"},
      "badge": True, "notify_errors": True, "launch_at_login": False, "auto_download_update": True,
      "feed": {"on": False, "host": "127.0.0.1", "port": 8766}}, DEFAULTS)
check("可选的间隔和保留天数", POLL_CHOICES == (10, 30, 60, 120, 300, 600, 1800) and RETENTION_CHOICES == (7, 30, 90, 365, 0), None)

s = Settings(tmpdir() / "settings.json")
check("没有文件时给默认值", s.get() == DEFAULTS)
saved = s.save({**DEFAULTS, "poll_sec": 60, "quiet": {"on": True, "from": "23:00", "to": "08:00"}})
check("保存后读回、权限 600", Settings(s.path).get()["poll_sec"] == 60 and oct(s.path.stat().st_mode & 0o777) == "0o600")
check("save 返回保存后的设置", saved == s.get() and saved["quiet"]["on"] is True, saved)
check("保存时把存放位置建出来（在临时 HOME 下）", (HOME / "Downloads" / "微信消息").is_dir() and (HOME / "Downloads" / "视频号").is_dir())
check("archive_dir / channels_dir 展开 ~", s.archive_dir() == HOME / "Downloads" / "微信消息" and s.channels_dir() == HOME / "Downloads" / "视频号",
      (s.archive_dir(), s.channels_dir()))
fresh = Settings(tmpdir() / "settings.json").get()
fresh["quiet"]["on"] = True
check("get 返回的是副本，改它不影响默认值", DEFAULTS["quiet"]["on"] is False and Settings(tmpdir() / "x.json").get() == DEFAULTS)
check("间隔不在可选里报错，点名刷新间隔", raises(lambda: s.save({**DEFAULTS, "poll_sec": 7}), ValueError, "刷新间隔"))
check("间隔写成布尔、字符串也不行", raises(lambda: s.save({**DEFAULTS, "poll_sec": True}), ValueError, "刷新间隔")
      and raises(lambda: s.save({**DEFAULTS, "poll_sec": "30"}), ValueError, "刷新间隔"))
check("保留天数不在可选里报错", raises(lambda: s.save({**DEFAULTS, "retention_days": 14}), ValueError, "保留"))
check("保留 0（一直留）可以", s.save({**DEFAULTS, "retention_days": 0})["retention_days"] == 0)
check("免打扰时间格式不对报错", raises(lambda: s.save({**DEFAULTS, "quiet": {"on": True, "from": "25:00", "to": "08:00"}}), ValueError, "免打扰"))
check("免打扰开关不是布尔报错", raises(lambda: s.save({**DEFAULTS, "quiet": {"on": "yes", "from": "23:00", "to": "08:00"}}), ValueError, "免打扰")
      and raises(lambda: s.save({**DEFAULTS, "quiet": "23:00-08:00"}), ValueError, "免打扰"))
check("存放位置要绝对路径或 ~ 开头", raises(lambda: s.save({**DEFAULTS, "archive_dir": "foo"}), ValueError, "存放位置"))
check("视频号存放位置同样检查", raises(lambda: s.save({**DEFAULTS, "channels_dir": ""}), ValueError, "存放位置"))
blocker = tmpdir() / "file"
blocker.write_text("x")
check("存放位置建不了报错并带路径", raises(lambda: s.save({**DEFAULTS, "archive_dir": str(blocker / "sub")}), ValueError, "存放位置建不了：" + str(blocker / "sub")))
check("开关项不是布尔报错", raises(lambda: s.save({**DEFAULTS, "badge": 1}), ValueError, "未读数")
      and raises(lambda: s.save({**DEFAULTS, "notify_errors": "on"}), ValueError, "通知")
      and raises(lambda: s.save({**DEFAULTS, "launch_at_login": None}), ValueError, "开机")
      and raises(lambda: s.save({**DEFAULTS, "auto_download_update": "yes"}), ValueError, "自动下载更新"))
before = s.path.read_bytes()
raises(lambda: s.save({**DEFAULTS, "poll_sec": 7}), ValueError)
check("不合法的保存不落盘", s.path.read_bytes() == before)
check("缺的项补默认值", Settings(write_json({"poll_sec": 10})).get() == {**DEFAULTS, "poll_sec": 10})
check("文件里不合法的项读出来用默认值，别的照旧", Settings(write_json({"poll_sec": 7, "retention_days": 90, "badge": "x"})).get()
      == {**DEFAULTS, "retention_days": 90})
bad = tmpdir() / "settings.json"
bad.write_text("{坏的")
check("文件不是 JSON 时用默认值", Settings(bad).get() == DEFAULTS)
q = lambda hm: s.in_quiet(datetime(2026, 12, 13, *hm))
s.save({**DEFAULTS, "quiet": {"on": True, "from": "23:00", "to": "08:00"}})
check("免打扰跨午夜", q((23, 30)) and q((7, 59)) and not q((8, 0)) and not q((12, 0)))
day = Settings(write_json({**DEFAULTS, "quiet": {"on": True, "from": "12:00", "to": "14:00"}}))
check("免打扰不跨午夜", day.in_quiet(datetime(2026, 12, 13, 12, 0)) and day.in_quiet(datetime(2026, 12, 13, 13, 59))
      and not day.in_quiet(datetime(2026, 12, 13, 14, 0)) and not day.in_quiet(datetime(2026, 12, 13, 11, 59)))
off = Settings(write_json({**DEFAULTS, "quiet": {"on": False, "from": "23:00", "to": "08:00"}}))
same = Settings(write_json({**DEFAULTS, "quiet": {"on": True, "from": "08:00", "to": "08:00"}}))
check("免打扰关着、起止相同都不算", not off.in_quiet(datetime(2026, 12, 13, 23, 30)) and not same.in_quiet(datetime(2026, 12, 13, 8, 0)))

# ~某人/... 里的某人不存在：Path.expanduser 会抛 RuntimeError，读和存都要当成不合法的存放位置
ghost = "~nosuchuser_xyz/a"
check("文件里存放位置是不存在的 ~某人：读出来用默认值，别的项照旧",
      Settings(write_json({"archive_dir": ghost, "poll_sec": 60})).get() == {**DEFAULTS, "poll_sec": 60})
check("保存 ~某人 的存放位置报错点名存放位置", raises(lambda: s.save({**DEFAULTS, "archive_dir": ghost}), ValueError, "存放位置")
      and raises(lambda: s.save({"channels_dir": ghost}), ValueError, "视频号存放位置"))
# 只给几项的保存：盖在现在已存的设置上，没给的保持原样（不是退回默认值）
part = Settings(tmpdir() / "settings.json")
part.save({"poll_sec": 60, "quiet": {"on": True, "from": "22:00", "to": "07:00"}})
part.save({"launch_at_login": True})
got = part.get()
check("只给一项的保存保留其余已存的项", got["poll_sec"] == 60 and got["launch_at_login"] is True
      and got["quiet"] == {"on": True, "from": "22:00", "to": "07:00"} and got["badge"] is True, got)
part.save({"quiet": {"on": False}})
check("免打扰只给一部分时，没给的起止保持原样", part.get()["quiet"] == {"on": False, "from": "22:00", "to": "07:00"}, part.get()["quiet"])
check("只给一项也照样校验、不落盘", raises(lambda: part.save({"poll_sec": 7}), ValueError, "刷新间隔") and part.get()["poll_sec"] == 60)

# 存放位置不能是应用程序、安装包里面，也不能是家目录、根目录本身（清理会在它下面按组名找文件夹）
for bad_dir, why in (("/Applications/Foo.app/Contents/x", "包"), ("~/Desktop/Tool.APP", "包"), ("~/x/Plugin.bundle/y", "包"),
                     ("~/a.pkg", "包"), ("~", "家目录"), ("~/", "家目录"), (str(HOME), "家目录"), ("~/Documents/..", "家目录"), ("/", "根目录")):
    check("存放位置不能是 %s（%s）" % (bad_dir, why), raises(lambda: s.save({"archive_dir": bad_dir}), ValueError, "存放位置"))
check("视频号存放位置同样不能是家目录", raises(lambda: s.save({"channels_dir": "~"}), ValueError, "视频号存放位置"))
check("提示说清楚为什么", raises(lambda: s.save({"archive_dir": "~"}), ValueError, "家目录")
      and raises(lambda: s.save({"archive_dir": "/Applications/Foo.app/x"}), ValueError, "应用程序"))
check("名字里带 app 但不是包的照样可以", s.save({"archive_dir": "~/myapp/微信", "channels_dir": "~/apps.d/视频号"})["archive_dir"] == "~/myapp/微信")
check("文件里存放位置写成家目录：读出来用默认值", Settings(write_json({"archive_dir": "~", "poll_sec": 60})).get() == {**DEFAULTS, "poll_sec": 60})

# 文件在、但手改坏了：broken() 为真（清理据此不删文件）；文件不在、缺几项都不算坏
broken = lambda path: hasattr(Settings, "broken") and Settings(path).broken()
missing = tmpdir() / "settings.json"
check("文件不在不算坏", hasattr(Settings, "broken") and Settings(missing).broken() is False)
check("缺几项不算坏、保存出来的不算坏", hasattr(Settings, "broken") and Settings(write_json({"poll_sec": 10})).broken() is False and part.broken() is False)
check("不是 JSON 算坏", broken(bad) is True)
check("不是对象算坏", broken(write_json([1, 2])) is True)
check("写了的项不合法算坏（读出来用了默认值）", broken(write_json({"retention_days": "7"})) is True and broken(write_json({"archive_dir": "~"})) is True)
locked = write_json({"poll_sec": 10})
os.chmod(locked, 0)
check("读不了算坏", broken(locked) is True)
os.chmod(locked, 0o600)

# ---------- 拉取口（feed）：开关、地址、端口 ----------
f = Settings(tmpdir() / "settings.json")
check("拉取口默认关、127.0.0.1:8766", f.get()["feed"] == {"on": False, "host": "127.0.0.1", "port": 8766}, f.get()["feed"])
check("拉取口：保存后读回", f.save({"feed": {"on": True, "host": "192.168.1.20", "port": 9000}})["feed"] == {"on": True, "host": "192.168.1.20", "port": 9000}
      and Settings(f.path).get()["feed"] == {"on": True, "host": "192.168.1.20", "port": 9000})
f.save({"feed": {"on": False}})
check("拉取口：只给一部分，没给的保持原样", f.get()["feed"] == {"on": False, "host": "192.168.1.20", "port": 9000}, f.get()["feed"])
f.save({"poll_sec": 60})
check("拉取口：保存别的项不动它", f.get()["feed"] == {"on": False, "host": "192.168.1.20", "port": 9000}, f.get()["feed"])
check("拉取口：多写的键丢掉", f.save({"feed": {"extra": 1}})["feed"] == {"on": False, "host": "192.168.1.20", "port": 9000})
f.save({"feed": {"host": "127.0.0.1", "port": 8766}})

for host in ("127.0.0.1", "0.0.0.0", "10.0.0.1", "10.255.255.255", "172.16.0.5", "172.31.255.254", "192.168.0.1", "192.168.255.254",
             "100.64.0.1", "100.100.100.100", "100.127.255.254"):
    check("拉取口地址 %s 可以" % host, f.save({"feed": {"host": host}})["feed"]["host"] == host)
for host in ("8.8.8.8", "1.1.1.1", "172.15.255.255", "172.32.0.1", "11.0.0.1", "192.167.1.1", "192.169.1.1", "169.254.1.1", "100.63.255.255", "100.128.0.1",
             "127.0.0.2", "255.255.255.255", "localhost", "example.com", "::1", "::", "[::1]", "", " 127.0.0.1", "127.0.0.1 ", "127.0.0.1\n",
             "127.0.0.1:8766", "http://127.0.0.1", "192.168.1", "010.0.0.1", "0x7f.0.0.1", "2130706433", "192.168.1.1/24", None, 1, True, ["127.0.0.1"]):
    check("拉取口地址 %r 拒，点名拉取口" % (host,), raises(lambda: f.save({"feed": {"host": host}}), ValueError, "拉取口"))
check("拉取口地址提示说清楚能填什么（含 Tailscale）", raises(lambda: f.save({"feed": {"host": "8.8.8.8"}}), ValueError, "127.0.0.1")
      and raises(lambda: f.save({"feed": {"host": "8.8.8.8"}}), ValueError, "私有") and raises(lambda: f.save({"feed": {"host": "8.8.8.8"}}), ValueError, "Tailscale"))

for port in (1024, 8766, 65535):
    check("拉取口端口 %d 可以" % port, f.save({"feed": {"port": port}})["feed"]["port"] == port)
for port in (0, 80, 1023, -1, 65536, 100000, "8766", 8766.0, True, False, None, [8766]):
    check("拉取口端口 %r 拒，点名拉取口" % (port,), raises(lambda: f.save({"feed": {"port": port}}), ValueError, "拉取口"))
for on in ("true", 1, 0, None, "on"):
    check("拉取口开关 %r 拒，点名拉取口" % (on,), raises(lambda: f.save({"feed": {"on": on}}), ValueError, "拉取口"))
for bad_feed in ("127.0.0.1:8766", 8766, None, [], True):
    check("拉取口设置不是对象 %r 拒" % (bad_feed,), raises(lambda: f.save({"feed": bad_feed}), ValueError, "拉取口"))

f.save({"feed": {"on": False, "host": "127.0.0.1", "port": 8766}})
check("端口等于控制台端口拒，点名拉取口和控制台", raises(lambda: f.save({"feed": {"port": 8765}}, console_port=8765), ValueError, "拉取口")
      and raises(lambda: f.save({"feed": {"port": 8765}}, console_port=8765), ValueError, "控制台"))
check("端口等于控制台端口：开着的也拒", raises(lambda: f.save({"feed": {"on": True, "port": 8765}}, console_port=8765), ValueError, "控制台"))
check("拒了不落盘", f.get()["feed"] == {"on": False, "host": "127.0.0.1", "port": 8766}, f.get()["feed"])
check("不给 console_port 就不比端口", f.save({"feed": {"port": 8765}})["feed"]["port"] == 8765)
check("端口不等于控制台端口可以", f.save({"feed": {"port": 8766}}, console_port=8765)["feed"]["port"] == 8766)
check("这次改了拉取口设置（哪怕只开开关），端口又和控制台撞上：拒", raises(lambda: f.save({"feed": {"on": True}}, console_port=8766), ValueError, "控制台"))
check("拉取口关着、这次没碰它：存别的项不被它拦（控制台正好用了 8766）", f.save({"poll_sec": 30}, console_port=8766)["poll_sec"] == 30)
f.save({"feed": {"on": True, "port": 9100}})
check("拉取口开着、端口和控制台撞上：存别的项也拦住（它绑不上）", raises(lambda: f.save({"poll_sec": 60}, console_port=9100), ValueError, "控制台")
      and f.get()["poll_sec"] == 30)
check("整份设置带 feed 一起存也检查", raises(lambda: f.save({**DEFAULTS, "feed": {"port": 8765}}, console_port=8765), ValueError, "控制台"))
check("console_port 是位置之外的可选参数（别的调用方不用改）", f.save({"poll_sec": 60})["poll_sec"] == 60)

before = f.path.read_bytes()
raises(lambda: f.save({"feed": {"host": "8.8.8.8"}}), ValueError)
check("拉取口不合法的保存不落盘", f.path.read_bytes() == before)

# 文件里手改坏了：读出来用默认值、算坏；没写算不坏
check("文件里拉取口写坏：读出来用默认值，别的项照旧",
      Settings(write_json({"feed": {"host": "8.8.8.8"}, "poll_sec": 60})).get() == {**DEFAULTS, "poll_sec": 60})
check("文件里拉取口写坏算坏", broken(write_json({"feed": {"port": 80}})) is True and broken(write_json({"feed": "x"})) is True
      and broken(write_json({"feed": {"on": "yes"}})) is True)
check("文件里拉取口缺几项：补默认值、不算坏", Settings(write_json({"feed": {"on": True}})).get()["feed"] == {"on": True, "host": "127.0.0.1", "port": 8766}
      and broken(write_json({"feed": {"on": True}})) is False and broken(write_json({"poll_sec": 10})) is False)

# ---------- auto_download_update + (st_mtime_ns, st_size, st_ino) 内存缓存 ----------
cs = Settings(tmpdir() / "settings.json")
check("auto_download_update 默认 True，可保存为 False 再改回 True",
      cs.get()["auto_download_update"] is True
      and cs.save({"auto_download_update": False})["auto_download_update"] is False
      and cs.get()["auto_download_update"] is False
      and cs.save({"auto_download_update": True})["auto_download_update"] is True)
check("文件里 auto_download_update 写坏算坏，读回用默认 True",
      broken(write_json({"auto_download_update": 1})) is True
      and Settings(write_json({"auto_download_update": 1, "poll_sec": 60})).get()["auto_download_update"] is True)

read_calls = [0]
orig_read_text = Path.read_text
def counting_read_text(self_path, *a, **kw):
    if self_path == cs.path:
        read_calls[0] += 1
    return orig_read_text(self_path, *a, **kw)

Path.read_text = counting_read_text
try:
    cs._cache = None
    first = cs.get()
    second = cs.get()
    check("文件未变时连续 get() 命中内存缓存，只读盘一次",
          read_calls[0] == 1 and first == second, read_calls)
    first["quiet"]["on"] = True
    first["feed"]["port"] = 9999
    check("get() 返回 deepcopy 副本，原地改嵌套字典不污染缓存",
          cs.get()["quiet"]["on"] is False and cs.get()["feed"]["port"] == 8766 and read_calls[0] == 1)
    # 外部手改磁盘文件（哪怕强制恢复旧 mtime，只要 size 或 inode 变了也能立刻察觉）
    old_st = cs.path.stat()
    cs.path.write_text('{"poll_sec": 120, "auto_download_update": false}\n', encoding="utf-8")
    os.utime(cs.path, ns=(old_st.st_atime_ns, old_st.st_mtime_ns))
    after_ext = cs.get()
    check("外部改盘（mtime 相同但 size 变化）立刻失效缓存并重读",
          read_calls[0] == 2 and after_ext["poll_sec"] == 120 and after_ext["auto_download_update"] is False,
          (read_calls, after_ext))
    # save() 直接刷新缓存：紧接着 get() 不用再读盘，且返回的新值也是 deepcopy
    saved_ret = cs.save({"poll_sec": 300})
    saved_ret["quiet"]["on"] = True
    calls_after_save = read_calls[0]
    after_save = cs.get()
    check("save() 同步刷新缓存并返回 deepcopy，紧接 get() 零读盘拿到最新值",
          after_save["poll_sec"] == 300 and after_save["quiet"]["on"] is False and read_calls[0] == calls_after_save,
          (read_calls, after_save))
    # 权限被外部改成不可读时也能立刻报 broken()
    os.chmod(cs.path, 0)
    try:
        check("已缓存文件被 chmod 0 后 broken() 仍立刻为 True", cs.broken() is True)
    finally:
        os.chmod(cs.path, 0o600)
    # 文件被外部删掉后回退到 DEFAULTS
    cs.path.unlink()
    check("已缓存文件被外部删除后立刻回退 DEFAULTS、broken=False",
          cs.get() == DEFAULTS and cs.broken() is False)
finally:
    Path.read_text = orig_read_text

summary()
