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
      "badge": True, "notify_errors": True, "launch_at_login": False}, DEFAULTS)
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
      and raises(lambda: s.save({**DEFAULTS, "launch_at_login": None}), ValueError, "开机"))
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

summary()
