"""设置向导核心单测（wechat_setup）：七步怎么判、运行（后台线程、一次一个、前置）、日志、状态文件、控制台重启、
一键更新的流程、App 管理权限、app 新版本、诊断报告。

全用假的：FakeWx（和 wechat_wxapp 同名的函数，全部可配）、假的 privileged / init / sessions / fetch（记下调用）、
可拨的时钟；HOME 指临时目录。不碰真的微信、~/.wechat-cli、osascript，不联网。

用法：.venv/bin/python tests/test_setup.py
"""
import getpass, json, os, pwd, shlex, stat, sys, threading, time
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJ))
from checks import check, raises, tmpdir, summary

HOME = tmpdir()
os.environ.update({"HOME": str(HOME), "XDG_CONFIG_HOME": str(HOME / ".config")})  # 要在导入模块之前设：KEYS_FILE 按它算
os.environ.pop("WEEXPORTER_APP", None)

import wechat_diagnose as D
import wechat_keys
import wechat_pipeline as pipeline
import wechat_setup as S
import wechat_wxapp

# 运行线程里漏出来的异常都记下：一条都不该有
LEAKED = []
threading.excepthook = lambda args: LEAKED.append(repr(args.exc_value))

CLI = str(HOME / ".venv" / "bin" / "wechat-cli")
DMG = "https://dldir1v6.qq.com/weixin/Universal/Mac/WeChatMac_4.2.1.dmg"
STEP_KEYS = {"key", "title", "state", "summary", "cause", "next", "action", "action_label", "blocked_by", "run_id"}
RUN_KEYS = {"run_id", "step", "action", "state", "started", "ended", "code", "progress", "cause", "next", "tail"}
T0 = 1797091200  # 台北 2026-12-13 00:00:00
CANCEL = "你在密码框点了取消"
APPMGMT = D.recognize("x", "Operation not permitted: /Applications/WeChat.app")
DISK = D.recognize("x", "PermissionError")
NOKEY = "扫描读到了微信的内存，但没找到密钥：刚登录时密钥可能还没进内存"
MEMORY = "读不了微信的内存：微信没重签，或重签后没有完全退出再打开"
RESIGNED = {"team": None, "adhoc": True, "task_allow": True}
TENCENT = {"team": wechat_wxapp.TEAM_ID, "adhoc": False, "task_allow": False}


# —— 假的东西 ——
class FakeWx:
    """wechat_wxapp 的替身：同名函数，状态全部可配；会改东西的调用记进 calls（privileged 也记进同一个列表，好看先后）。"""

    def __init__(self, **kw):
        self.calls = []
        self.files = "ok"  # ok / denied（files_dir 抛 PermissionError）/ missing（目录不在）
        self.version = "4.2.1"  # 已装版本；None 是没装
        self.latest = {"version": "4.2.1", "url": DMG, "size": 3}  # 腾讯官网；None 是查不到
        self.sig = dict(RESIGNED)
        self.pid = None
        self.written = True
        self.quits = True
        self.verify_error = None
        self.open_error = None
        self.mount = tmpdir()
        self.account = HOME / "xwechat_files" / "wxid_abc"
        self.__dict__.update(kw)

    def files_dir(self):
        if self.files == "denied":
            raise PermissionError(1, "Operation not permitted")
        d = HOME / "xwechat_files"
        if self.files == "ok":
            d.mkdir(exist_ok=True)
            return d
        return HOME / "没有这个目录"

    def installed(self, app=None):
        return {"version": self.version, "bundle_id": wechat_wxapp.BUNDLE_ID} if self.version else None

    def signature(self, app=None, run=None):
        return dict(self.sig)

    def older(self, installed, latest):
        return wechat_wxapp.older(installed, latest)

    def official_latest(self, fetch=None):
        self.calls.append("official_latest")
        return dict(self.latest) if self.latest else None

    def download(self, url, dest, size, progress, fetch=None):
        self.calls.append("download")
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b"x" * size)
        progress(size, size)
        return Path(dest)

    def verify_package(self, dmg, version, run=None):
        self.calls.append("verify_package")
        if self.verify_error:
            raise self.verify_error
        return self.mount

    def detach(self, mount, run=None):
        self.calls.append("detach")

    def running_pid(self, run=None):
        return self.pid

    def started_at(self, pid, run=None, now=None):
        return 100.0

    def current_account(self):
        return self.account

    def written_since(self, account, ts):
        return self.written

    def open_wechat(self, run=None):
        self.calls.append("open_wechat")
        if self.open_error:
            raise self.open_error

    def open_pane(self, which, run=None):
        self.calls.append("open_pane:" + which)

    def quit_wechat(self, run=None, wait=10):
        self.calls.append("quit_wechat")
        if self.quits:
            self.pid = None
        return self.quits


class Priv:
    """假的 pipeline.run_privileged：可选跑 on_run，把 output 接在日志后面，回 code 或抛 error。"""

    def __init__(self, calls, code=0, output="", error=None, on_run=None):
        self.calls, self.code, self.output, self.error, self.on_run, self.commands = calls, code, output, error, on_run, []

    def __call__(self, command, log, prompt, timeout=600):
        self.calls.append("privileged")
        self.commands.append((command, prompt))
        if self.on_run:
            self.on_run(command, log, prompt)
        with open(log, "a", encoding="utf-8") as f:
            f.write(self.output)
        if self.error:
            raise self.error
        return self.code


class Init:
    """假的 pipeline.run_init_privileged：输出接在日志后面，把 keys 写进 KEYS_FILE，回条目数；或抛 error。"""

    def __init__(self, keys=None, output="", error=None):
        self.keys, self.output, self.error, self.calls = keys or {}, output, error, []

    def __call__(self, wechat_cli, log=None, timeout=180):
        self.calls.append(wechat_cli)
        with open(log, "a", encoding="utf-8") as f:
            f.write(self.output)
        if self.error:
            raise self.error
        set_keys(self.keys)
        return len(self.keys)


class Sessions:
    """假的 pipeline.list_sessions。gate 不为 None 时等它放行（模拟卡住）。"""

    def __init__(self, error=None):
        self.error, self.gate, self.calls = error, None, []

    def __call__(self, wechat_cli, limit=50):
        self.calls.append((wechat_cli, limit))
        if self.gate is not None:
            self.gate.wait(5)
        if self.error:
            raise self.error
        return [{"username": "wxid_abc"}]


class Fetch:
    """app_update 用的假 fetch：fetch(url) -> dict。"""

    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.calls = reply, error, []

    def __call__(self, url):
        self.calls.append(url)
        if self.error:
            raise self.error
        return self.reply


class Clock:
    def __init__(self, t=T0, step=0.0):
        self.t, self.step = float(t), step

    def __call__(self):
        t = self.t
        self.t += self.step
        return t


def set_keys(obj):
    pipeline.KEYS_FILE.parent.mkdir(parents=True, exist_ok=True)
    pipeline.KEYS_FILE.write_text(json.dumps(obj), encoding="utf-8")


def no_keys():
    pipeline.KEYS_FILE.unlink(missing_ok=True)


def make(wx=None, priv=None, init=None, sessions=None, fetch=None, now=None, folder=None):
    wx = wx or FakeWx()
    f = dict(wx=wx, priv=priv or Priv(wx.calls), init=init or Init(), sessions=sessions or Sessions(),
             fetch=fetch or Fetch(error=OSError("测试不联网")), now=now or Clock())
    f["s"] = S.Setup(folder or tmpdir(), lambda: CLI, wx=wx, privileged=f["priv"], init=f["init"],
                     sessions=f["sessions"], fetch=f["fetch"], now=f["now"])
    return f


def wait(s, run_id):
    """等这次运行跑完，回它的 run_info。"""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        info = s.run_info(run_id)
        if info and info["state"] != "running" and s.current() is None:
            return info
        time.sleep(0.005)
    return s.run_info(run_id)


def by_key(s):
    return {x["key"]: x for x in s.steps()}


# —— 固定值 ——
check("STEPS", S.STEPS == ("disk", "appmgmt", "wechat", "sign", "login", "keys", "read"), S.STEPS)
check("VERSION 是 1.0.0", S.app_version() == "1.0.0", S.app_version())
check("SetupBusy 是 ValueError", issubclass(S.SetupBusy, ValueError))

# —— 全新机器：没权限、没密钥 ——
no_keys()
f = make(FakeWx(files="denied", sig=dict(TENCENT)), sessions=Sessions(error=pipeline.PipelineError("读取微信数据失败：没有配置")))
s = f["s"]
check("全新（还没 steps）：done False，但 summary()['done'] 是 None（三态未知）",
      s.done() is False and s.summary() == {"done": None, "attention": False, "translocated": False}, s.summary())
steps = s.steps()
st = {x["key"]: x for x in steps}
check("七步、按顺序", [x["key"] for x in steps] == list(S.STEPS), [x["key"] for x in steps])
check("标题", [x["title"] for x in steps] == ["完全磁盘访问权限", "App 管理权限", "微信", "重新签名微信", "打开并登录微信",
                                            "提取数据库密钥", "读到消息"], [x["title"] for x in steps])
check("每步的键齐全", all(set(x) == STEP_KEYS for x in steps), [sorted(x) for x in steps])
check("全新：disk todo、打开设置、原因是完全磁盘访问",
      (st["disk"]["state"], st["disk"]["action"], st["disk"]["action_label"], st["disk"]["cause"]) == ("todo", "open", "打开设置", DISK["cause"]),
      st["disk"])
check("全新：keys todo、提取密钥、等第 4、5 步",
      (st["keys"]["state"], st["keys"]["action"], st["keys"]["action_label"], st["keys"]["blocked_by"]) == ("todo", "extract", "提取密钥", ["sign", "login"]),
      st["keys"])
check("全新：appmgmt unknown", st["appmgmt"]["state"] == "unknown" and st["appmgmt"]["action"] == "open", st["appmgmt"])
check("全新：sign todo、重新签名", (st["sign"]["state"], st["sign"]["action"], st["sign"]["action_label"]) == ("todo", "resign", "重新签名"), st["sign"])
check("全新：login todo、打开微信", (st["login"]["state"], st["login"]["action"], st["login"]["action_label"]) == ("todo", "open", "打开微信"), st["login"])
check("全新（R22）：read todo「先提取密钥」、等第 6 步",
      (st["read"]["state"], st["read"]["summary"], st["read"]["action"], st["read"]["action_label"], st["read"]["blocked_by"])
      == ("todo", "先提取密钥", "check", "再读一次", ["keys"]), st["read"])
check("全新（R22）：没密钥不起 wechat-cli", f["sessions"].calls == [], f["sessions"].calls)
check("全新：sign、login 不挡（微信装了）", st["sign"]["blocked_by"] == [] and st["login"]["blocked_by"] == [], (st["sign"], st["login"]))
check("全新：没有运行 run_id 是 None", all(x["run_id"] is None for x in steps))
check("全新：done False", s.done() is False)
check("全新：summary", s.summary() == {"done": False, "attention": False, "translocated": False}, s.summary())

# 目录不在：unknown
f = make(FakeWx(files="missing"))
st = by_key(f["s"])
check("数据目录不在：disk unknown", st["disk"]["state"] == "unknown" and st["disk"]["summary"] == "微信还没登录过，登录后再查", st["disk"])

# —— 全好：已有密钥、读得到 ——
set_keys({"db1": "k"})
f = make(FakeWx(sig=dict(TENCENT)))
s = f["s"]
check("全好（还没 steps）：summary()['done'] 先是 None", s.summary()["done"] is None, s.summary())
st = by_key(s)
check("全好（steps 之后）：summary()['done'] 是 True（布尔）", s.summary()["done"] is True, s.summary())
check("全好：done True", s.done() is True, {k: v["state"] for k, v in st.items()})
check("全好：sign skip「以后提取密钥时再签」、没按钮",
      (st["sign"]["state"], st["sign"]["summary"], st["sign"]["action"]) == ("skip", "以后提取密钥时再签", ""), st["sign"])
check("全好：login skip「不需要」", (st["login"]["state"], st["login"]["summary"]) == ("skip", "不需要"), st["login"])
check("全好：disk、keys、read ok", [st[k]["state"] for k in ("disk", "keys", "read")] == ["ok"] * 3)
check("全好：keys 没按钮、不挡", st["keys"]["action"] == "" and st["keys"]["blocked_by"] == [], st["keys"])
check("全好：wechat ok", st["wechat"]["state"] == "ok" and st["wechat"]["action"] == "", st["wechat"])
state_file = s.folder / "setup-state.json"
saved = json.loads(state_file.read_text(encoding="utf-8"))
check("全好：第一次 done 写 completed_at", saved.get("completed_at") == T0, saved)
check("状态文件 600", stat.S_IMODE(state_file.stat().st_mode) == 0o600, oct(state_file.stat().st_mode))
check("全好：attention False", s.attention() is False)

# 读消息缓存 60 秒（R6）
sess = f["sessions"]
n = len(sess.calls)
s.steps()
check("读消息 60 秒内不再起 wechat-cli", len(sess.calls) == n, sess.calls)
check("读消息用 cli_bin、limit=1", sess.calls[0] == (CLI, 1), sess.calls)
f["now"].t += 61
s.steps()
check("过 60 秒再查", len(sess.calls) == n + 1, sess.calls)

# —— 微信比官网旧 / 没装 / 查不到官网 ——
f = make(FakeWx(version="4.1.11", sig=dict(TENCENT)))
st = by_key(f["s"])
check("比官网旧：wechat todo、一键更新", (st["wechat"]["state"], st["wechat"]["summary"], st["wechat"]["action"], st["wechat"]["action_label"])
      == ("todo", "你的是 4.1.11，腾讯官网是 4.2.1", "update", "一键更新"), st["wechat"])
check("比官网旧：其余都好 done 仍 True", f["s"].done() is True)
wx = f["wx"]
f["s"].steps()
check("官网版本缓存：同一天只查一次", wx.calls.count("official_latest") == 1, wx.calls)
f["now"].t += 86401
f["s"].steps()
check("官网版本缓存：过一天再查", wx.calls.count("official_latest") == 2, wx.calls)

f = make(FakeWx(version=None))
st = by_key(f["s"])
check("没装：wechat todo、一键安装", (st["wechat"]["state"], st["wechat"]["action"], st["wechat"]["action_label"]) == ("todo", "install", "一键安装"), st["wechat"])
check("没装：wechat_info", f["s"].wechat_info() == {"version": None, "official": {"version": "4.2.1", "size": 3}, "signature": None},
      f["s"].wechat_info())

# 没装微信：第 4、5、6 步都等第 3 步（R21）
no_keys()
f = make(FakeWx(version=None, sig={"team": None, "adhoc": False, "task_allow": False}, pid=None))
s = f["s"]
st = by_key(s)
check("没装（R21）：sign、login 挡在 wechat", st["sign"]["blocked_by"] == ["wechat"] and st["login"]["blocked_by"] == ["wechat"],
      (st["sign"], st["login"]))
check("没装（R21）：keys 挡在 wechat 和第 4、5 步", st["keys"]["blocked_by"] == ["wechat", "sign", "login"], st["keys"])
for step, action in (("sign", "resign"), ("sign", "quit"), ("keys", "extract")):
    check(f"没装（R21）：run {step}/{action} ValueError「先装好微信（第 3 步）」",
          raises(lambda: s.run(step, action), ValueError, "先装好微信（第 3 步）"))
check("没装（R21）：没调 privileged / init、没留下运行",
      f["priv"].commands == [] and f["init"].calls == [] and not list((s.folder / "setup-log").glob("*.log")))
check("没装（R21）：一键安装照样能跑", wait(s, s.run("wechat", "install"))["state"] == "ok")
f["wx"].version = "4.2.1"  # 装上了
st = by_key(s)
check("装上了：不再挡", st["sign"]["blocked_by"] == [] and st["keys"]["blocked_by"] == ["sign", "login"], (st["sign"], st["keys"]))

# 没有能用的密钥：「读到消息」todo、不起 wechat-cli；再读一次照样能点（不设前置），失败了也不变红（R22）
f = make(sessions=Sessions(error=pipeline.PipelineError("读取微信数据失败：没有密钥")))
s = f["s"]
info = wait(s, s.run("read", "check"))
check("没密钥（R22）：read/check 不设前置、跑了（失败）", info["state"] == "failed" and len(f["sessions"].calls) == 1, info)
st = by_key(s)
check("没密钥（R22）：那次失败不把 read 变红", (st["read"]["state"], st["read"]["cause"], st["read"]["run_id"]) == ("todo", "", info["run_id"]), st["read"])
check("没密钥（R22）：steps 不起 wechat-cli", len(f["sessions"].calls) == 1, f["sessions"].calls)
set_keys({})
st = by_key(s)
check("0 个密钥（R22）：read 也是 todo", st["keys"]["state"] == "failed" and st["read"]["state"] == "todo" and len(f["sessions"].calls) == 1,
      (st["keys"]["state"], st["read"]))
set_keys({"db1": "k"})
st = by_key(s)
check("有密钥了：现查、读不到就 failed", st["read"]["state"] == "failed" and st["read"]["blocked_by"] == [] and len(f["sessions"].calls) == 2,
      st["read"])
set_keys({"db1": "k"})

f = make(FakeWx(latest=None))
st = by_key(f["s"])
check("查不到官网：wechat ok「查不到腾讯最新版本」", (st["wechat"]["state"], st["wechat"]["summary"]) == ("ok", "查不到腾讯最新版本"), st["wechat"])
f["s"].steps()
check("查不到也缓存", f["wx"].calls.count("official_latest") == 1, f["wx"].calls)
check("查不到官网：update 前置 ValueError", raises(lambda: f["s"].run("wechat", "update"), ValueError, "查不到腾讯最新版本，到官网下载"))
check("查不到官网：wechat_info official None", f["s"].wechat_info()["official"] is None)

# wechat_info 的签名
for sig, want in ((TENCENT, "tencent"), (RESIGNED, "adhoc+task_allow"), ({"team": None, "adhoc": True, "task_allow": False}, "adhoc")):
    info = make(FakeWx(sig=dict(sig))).get("s").wechat_info()
    check(f"wechat_info 签名 {want}", info == {"version": "4.2.1", "official": {"version": "4.2.1", "size": 3}, "signature": want}, info)

# —— App 管理：unknown → resign 成功 ok → resign 被拦 failed ——
no_keys()
f = make(FakeWx(sig=dict(TENCENT)), now=Clock(step=1))
s, priv = f["s"], f["priv"]
check("appmgmt 开始 unknown", by_key(s)["appmgmt"]["state"] == "unknown")
rid = s.run("sign", "resign")
info = wait(s, rid)
check("resign 成功", info["state"] == "ok" and info["code"] == 0 and info["cause"] == "", info)
check("run_info 的键", set(info) == RUN_KEYS, sorted(info))
cmd, prompt = priv.commands[0]
check("resign 命令", shlex.split(cmd) == [sys.executable, "-I", str(PROJ / "wechat_privileged.py"), "resign", "/Applications/WeChat.app"], cmd)
check("resign 密码框说明", prompt == "微信监控转发要对微信重新签名", prompt)
check("resign 成功后 appmgmt ok", by_key(s)["appmgmt"]["state"] == "ok")
priv.code, priv.output = 1, "codesign: /Applications/WeChat.app: Operation not permitted\n"
rid2 = s.run("sign", "resign")
info = wait(s, rid2)
check("resign 被拦：运行 failed、原因 App 管理", info["state"] == "failed" and info["code"] == 1 and info["cause"] == APPMGMT["cause"], info)
check("resign 被拦：tail 有原始输出", "Operation not permitted" in info["tail"], info["tail"])
st = by_key(s)
check("resign 被拦：appmgmt failed、带原因和那次运行",
      (st["appmgmt"]["state"], st["appmgmt"]["cause"], st["appmgmt"]["next"], st["appmgmt"]["run_id"]) == ("failed", APPMGMT["cause"], APPMGMT["next"], rid2),
      st["appmgmt"])
check("resign 被拦：sign 显示那次的原因", (st["sign"]["state"], st["sign"]["cause"], st["sign"]["run_id"]) == ("failed", APPMGMT["cause"], rid2), st["sign"])
priv.code, priv.output = 0, ""
wait(s, s.run("sign", "resign"))
check("之后 resign 成功：appmgmt 又 ok", by_key(s)["appmgmt"]["state"] == "ok")
check("resign 成功后记下 appmgmt_ok_version 等于当前 app_version()",
      json.loads((s.folder / "setup-state.json").read_text(encoding="utf-8")).get("appmgmt_ok_version") == S.app_version())

# app_version() 升级后：旧版本记下的 appmgmt_ok 因 ad-hoc cdhash 变化必须失效，回到 unknown；旧版无 appmgmt_ok_version 但版本未变时仍兼容
orig_app_ver = S.app_version
try:
    S.app_version = lambda: "1.2.0"
    check("应用版本变为 1.2.0 后 steps() 重置陈旧 appmgmt_ok 回 unknown", by_key(s)["appmgmt"]["state"] == "unknown")
finally:
    S.app_version = orig_app_ver

leg_dir = tmpdir()
(leg_dir / "setup-state.json").write_text(json.dumps({"appmgmt_ok": 1000}), encoding="utf-8")
f_leg = make(FakeWx(sig=dict(TENCENT)), folder=leg_dir)
check("兼容旧版状态文件：无 appmgmt_ok_version 且应用未升级时保留 appmgmt ok",
      by_key(f_leg["s"])["appmgmt"]["state"] == "ok")
try:
    S.app_version = lambda: "1.2.0"
    f_leg_upg = make(FakeWx(sig=dict(TENCENT)), folder=leg_dir)
    check("旧版状态文件在下次升级到 1.2.0 启动后重置 appmgmt 为 unknown",
          by_key(f_leg_upg["s"])["appmgmt"]["state"] == "unknown")
finally:
    S.app_version = orig_app_ver

f_clr = make(FakeWx(sig=dict(TENCENT)))
wait(f_clr["s"], f_clr["s"].run("sign", "resign"))
check("clear_appmgmt 前为 ok", by_key(f_clr["s"])["appmgmt"]["state"] == "ok")
f_clr["s"].clear_appmgmt()
check("clear_appmgmt 后重置回 unknown", by_key(f_clr["s"])["appmgmt"]["state"] == "unknown")

# 密码框点了取消
priv.error = pipeline.PipelineError("已取消")
info = wait(s, s.run("sign", "resign"))
check("取消：运行 failed、原因认得出", info["state"] == "failed" and info["cause"] == CANCEL, info)
priv.error = None

# —— 微信在跑时不能 resign；退出微信 ——
f = make(FakeWx(sig=dict(TENCENT), pid=123))
s = f["s"]
st = by_key(s)
check("微信在跑：sign 的按钮是「先退出微信」", (st["sign"]["action"], st["sign"]["action_label"]) == ("quit", "先退出微信"), st["sign"])
check("微信在跑：resign ValueError「请先退出微信」", raises(lambda: s.run("sign", "resign"), ValueError, "请先退出微信"))
check("微信在跑：privileged 没被调", f["priv"].commands == [])
check("微信在跑：没留下运行", s.current() is None and not list((s.folder / "setup-log").glob("*.log")))
f["wx"].quits = False
info = wait(s, s.run("sign", "quit"))
check("退不掉：quit 运行 failed「请先手动退出微信」", info["state"] == "failed" and info["cause"] == "请先手动退出微信", info)
check("退不掉：sign 显示原因", by_key(s)["sign"]["cause"] == "请先手动退出微信")
f["wx"].pid = None  # 用户自己退了：那次 quit 的原因不再挂着
st = by_key(s)
check("自己退了：sign 回到「重新签名」、不挂旧原因", (st["sign"]["state"], st["sign"]["action"], st["sign"]["cause"]) == ("todo", "resign", ""), st["sign"])
f["wx"].pid, f["wx"].quits = 123, True
info = wait(s, s.run("sign", "quit"))
check("退得掉：quit 运行 ok", info["state"] == "ok" and "quit_wechat" in f["wx"].calls, info)

# —— 一次只跑一步 ——
set_keys({"db1": "k"})
f = make()
s, sess = f["s"], f["sessions"]
s.steps()  # 先把读消息的结果缓存上，下面卡住 sessions 时 steps() 不用再起
sess.gate = threading.Event()
rid = s.run("read", "check")
check("跑着时再 run：SetupBusy", raises(lambda: s.run("read", "check"), S.SetupBusy, "已经有一步在运行，等它跑完"))
check("跑着时 run 别的也 SetupBusy", raises(lambda: s.run("sign", "quit"), S.SetupBusy))
cur = s.current()
check("current 是那次运行", cur is not None and cur["run_id"] == rid and cur["state"] == "running" and set(cur) == RUN_KEYS, cur)
st = by_key(s)
check("跑着的那步是 running", (st["read"]["state"], st["read"]["run_id"]) == ("running", rid), st["read"])
check("跑着时 done 不受 running 影响", s.done() is True)
sess.gate.set()
info = wait(s, rid)
check("放行后跑完 ok", info["state"] == "ok" and s.current() is None, info)
check("不认识的组合 ValueError", all(raises(lambda a=a: s.run(*a), ValueError) for a in (("nope", "x"), ("disk", "open"), ("read", "extract"), ("login", "open"))))
check("不认识的组合不是 SetupBusy", not raises(lambda: s.run("nope", "x"), S.SetupBusy))

# open：不记日志的即时动作
s.open("disk")
s.open("appmgmt")
s.open("login")
check("open", f["wx"].calls[-3:] == ["open_pane:disk", "open_pane:appmgmt", "open_wechat"], f["wx"].calls)
check("open 别的 ValueError", raises(lambda: s.open("keys"), ValueError))

# —— 提取密钥（wechat_keys）：前置、缺账号、取消/读内存/编译错不涨 zero_keys、0 个两次、旧文件在但非 0 仍算失败、成功 ——
OWNER = pwd.getpwuid(os.getuid()).pw_name
no_keys()
f = make(FakeWx(pid=123), sessions=Sessions(error=pipeline.PipelineError("读取微信数据失败：没有密钥")))
s, priv, init, wx = f["s"], f["priv"], f["init"], f["wx"]
wx.written = False
check("没登录：extract ValueError「先完成第 4、5 步」", raises(lambda: s.run("keys", "extract"), ValueError, "先完成第 4、5 步"))
check("没登录：keys 挡在 login", by_key(s)["keys"]["blocked_by"] == ["login"])
wx.written = True
st = by_key(s)
check("登录了：sign、login ok，keys 不挡", (st["sign"]["state"], st["login"]["state"], st["keys"]["blocked_by"]) == ("ok", "ok", []),
      {k: st[k]["state"] for k in st})

# 跑起来时找不到当前账号目录：抛 _Fail，不调 privileged，不涨 zero_keys
wx.account = None
info_noacct = wait(s, s.run("keys", "extract"))
check("缺当前账号目录：运行 failed、原因明确、不调 privileged、不涨 zero_keys",
      info_noacct["state"] == "failed" and info_noacct["cause"] == "找不到当前登录的微信账号目录"
      and info_noacct["next"] == "先打开并登录微信（第 5 步）"
      and priv.commands == [] and json.loads((s.folder / "setup-state.json").read_text()).get("zero_keys", 0) == 0,
      info_noacct)
wx.account = HOME / "xwechat_files" / "wxid_abc"

# 密码框点了取消：不涨 zero_keys
priv.error = pipeline.PipelineError("已取消")
info_cancel = wait(s, s.run("keys", "extract"))
check("extract 取消密码框：failed 认出取消，不涨 zero_keys",
      info_cancel["state"] == "failed" and info_cancel["cause"] == CANCEL
      and json.loads((s.folder / "setup-state.json").read_text()).get("zero_keys", 0) == 0,
      info_cancel)
priv.error = None

# 读内存被拒（wechat_keys 输出中文诊断 + 提取到 0 个数据库密钥）：认成 MEMORY，不涨 zero_keys
priv.code = 1
priv.output = "扫描未取到密钥：调试/读内存被系统拒绝：macOS 上需要把微信 ad-hoc 重签。\n提取到 0 个数据库密钥\n"
info_tfp = wait(s, s.run("keys", "extract"))
check("extract 读内存被拒：认成 MEMORY、退出码 1、不涨 zero_keys",
      info_tfp["state"] == "failed" and info_tfp["code"] == 1 and info_tfp["cause"] == MEMORY
      and json.loads((s.folder / "setup-state.json").read_text()).get("zero_keys", 0) == 0,
      info_tfp)

# 编译器 / 命令行工具缺失失败：认成编译/命令行工具问题（不能误报 NOKEY），不涨 zero_keys
for cc_label, cc_out in (
    ("CalledProcessError", "扫描未取到密钥：subprocess.CalledProcessError: Command '['/usr/bin/cc']' returned non-zero exit status 1.\n提取到 0 个数据库密钥\n"),
    ("xcode-select:", "扫描未取到密钥：xcode-select: note: No developer tools were found\n提取到 0 个数据库密钥\n"),
):
    priv.code = 1
    priv.output = cc_out
    info_cc = wait(s, s.run("keys", "extract"))
    check("extract 编译器报错（" + cc_label + "）：运行 failed、不误诊成 NOKEY、提示装命令行工具、不涨 zero_keys",
          info_cc["state"] == "failed" and info_cc["code"] == 1
          and info_cc["cause"] != NOKEY and "xcode-select --install" in info_cc["next"]
          and by_key(s)["keys"]["cause"] == info_cc["cause"]
          and json.loads((s.folder / "setup-state.json").read_text()).get("zero_keys", 0) == 0,
          info_cc)

# 扫描前失败（微信刚退出 / 找不到微信库目录 / db-dir 不存在）：也不误诊成 NOKEY、不涨 zero_keys
for pre_label, pre_out, want_hint in (
    ("没有找到运行中的微信", "扫描未取到密钥：没有找到运行中的微信（先启动并登录）\n提取到 0 个数据库密钥\n", "打开"),
    ("找不到微信库目录", "扫描未取到密钥：找不到微信库目录（~/Library/Containers/com.tencent.xinWeChat/...）\n提取到 0 个数据库密钥\n", "完全磁盘访问权限"),
    ("db-dir 不存在", "db-dir 不存在: /tmp/db_storage\n提取到 0 个数据库密钥\n", "完全磁盘访问权限"),
):
    priv.code = 1
    priv.output = pre_out
    info_pre = wait(s, s.run("keys", "extract"))
    check("extract 扫描前失败（" + pre_label + "）：不误诊成 NOKEY、给出对应指引、不涨 zero_keys",
          info_pre["state"] == "failed" and info_pre["code"] == 1
          and info_pre["cause"] != NOKEY and want_hint in info_pre["next"]
          and json.loads((s.folder / "setup-state.json").read_text()).get("zero_keys", 0) == 0,
          info_pre)

# 真正的 0 密钥（wechat_keys 退出 1，磁盘上无 all_keys.json）：涨 zero_keys，第一次劝再试，第二次劝发诊断报告
# 同时核对命令拼的是 wechat_keys.extract_command(owner, db_dir, sys.executable)，不用 LOGNAME，不调旧 init
saved_logname = os.environ.get("LOGNAME")
os.environ["LOGNAME"] = "spoofed_logname"
try:
    priv.commands.clear()
    priv.code = 1
    priv.output = "扫描未取到密钥：没有在内存里找到密钥 blob（确认微信已登录并有聊天记录）\n提取到 0 个数据库密钥\n"
    rid_zero1 = s.run("keys", "extract")
    info = wait(s, rid_zero1)
finally:
    if saved_logname is None:
        os.environ.pop("LOGNAME", None)
    else:
        os.environ["LOGNAME"] = saved_logname
want_db_dir = str(wx.account / "db_storage")
want_cmd = wechat_keys.extract_command(OWNER, want_db_dir, sys.executable)
check("extract 走 wechat_keys.extract_command（owner 用 pwd 不用 LOGNAME）+ run_privileged，不再调 run_init_privileged",
      priv.commands == [(want_cmd, "微信监控转发要提取微信数据库密钥")] and init.calls == [],
      (priv.commands, want_cmd, init.calls))
check("extract 日志记下命令（主目录换成 ~）", "wechat_keys.py extract" in (s.log_text(rid_zero1) or "")
      and "~/xwechat_files/wxid_abc/db_storage" in (s.log_text(rid_zero1) or ""), s.log_text(rid_zero1))
check("0 个：运行 failed、退出码 1、原因 0 个密钥、劝再试",
      info["state"] == "failed" and info["code"] == 1 and info["cause"] == NOKEY and "再试一次" in info["next"], info)
st = by_key(s)
check("0 个一次（磁盘无 all_keys.json）：keys failed、「再试一次」、还不劝发报告",
      (st["keys"]["state"], st["keys"]["summary"], st["keys"]["action_label"]) == ("failed", "提取到 0 个数据库密钥", "再试一次")
      and "诊断报告" not in st["keys"]["next"], st["keys"])
info2 = wait(s, s.run("keys", "extract"))
st = by_key(s)
check("0 个两次：运行和 steps 的 next 都含「诊断报告」",
      "诊断报告" in info2["next"] and "4.2.1 还没验证过" in info2["next"] and "诊断报告" in st["keys"]["next"],
      (info2, st["keys"]))
check("0 个两次：zero_keys 记到 2", json.loads((s.folder / "setup-state.json").read_text())["zero_keys"] == 2)

# 提取成功（code == 0 且写出密钥）：zero_keys 清零，keys 变 ok
priv.code = 0
priv.output = "匹配到库: 2  (HMAC 通过 2，HMAC 不过 0)\n提取到 2 个数据库密钥\n"
priv.on_run = lambda *_: set_keys({"message/message_0.db": {"enc_key": "a" * 64}, "session/session.db": {"enc_key": "b" * 64}})
info_ok = wait(s, s.run("keys", "extract"))
priv.on_run = None
check("提到了：运行 ok、zero_keys 清零",
      info_ok["state"] == "ok" and info_ok["code"] == 0
      and json.loads((s.folder / "setup-state.json").read_text())["zero_keys"] == 0, info_ok)
check("提到了：keys ok（2 个）", (by_key(s)["keys"]["state"], by_key(s)["keys"]["summary"]) == ("ok", "有 2 个数据库密钥"), by_key(s)["keys"])

# 即使磁盘上残留旧账号的 all_keys.json（read 失败，not have_data），只要重新提取失败，运行和 steps() 的 keys 都必须显示 failed 及原因
priv.code = 1
priv.output = "状态目录中存在硬链接文件，拒绝操作\n"
info_stale = wait(s, s.run("keys", "extract"))
check("旧 all_keys.json 仍在但退出码非 0：本次运行必须算 failed、退出码 1",
      info_stale["state"] == "failed" and info_stale["code"] == 1, info_stale)
st_stale = by_key(s)["keys"]
check("旧 all_keys.json 仍在且读不出数据（not have_data）：steps() 里 keys 叠加 failed、cause、next 和提取按钮",
      st_stale["state"] == "failed" and bool(st_stale["cause"]) and st_stale["cause"] == info_stale["cause"]
      and bool(st_stale["next"]) and st_stale["next"] == info_stale["next"]
      and st_stale["action"] == "extract" and st_stale["run_id"] == info_stale["run_id"]
      and s.done() is False, st_stale)

# 旧 all_keys.json 仍在时取消密码框：同样在 steps() 里显示取消原因，而不是回跳成绿色 ok
priv.error = pipeline.PipelineError("已取消")
info_stale_cancel = wait(s, s.run("keys", "extract"))
priv.error = None
st_stale_cancel = by_key(s)["keys"]
check("旧 all_keys.json 仍在但取消密码框：steps() 里 keys 显示 failed 与取消原因",
      st_stale_cancel["state"] == "failed" and st_stale_cancel["cause"] == CANCEL
      and st_stale_cancel["run_id"] == info_stale_cancel["run_id"], st_stale_cancel)

# 一旦磁盘上的密钥能正常读出当前账号数据（have_data 为 True），旧的失败记录不再把 keys 盖成 failed，done() 为 True
f["sessions"].error = None
s._read = None
st_recovered = by_key(s)["keys"]
check("密钥能读出当前账号数据（have_data=True）：keys 回到 ok、无按钮、done 为 True",
      st_recovered["state"] == "ok" and st_recovered["cause"] == "" and st_recovered["action"] == ""
      and s.done() is True, st_recovered)

# —— 控制台重启（Review Focus 4）——
no_keys()
folder = tmpdir()
rid = "20261213-000000-sign"
(folder / "setup-log").mkdir()
(folder / "setup-log" / f"{rid}.log").write_text("开始 2026-12-13 00:00:00\n步骤 重新签名微信 · 重新签名\n", encoding="utf-8")
(folder / "setup-state.json").write_text(json.dumps({"runs": {rid: {
    "run_id": rid, "step": "sign", "action": "resign", "state": "running", "started": "2026-12-13 00:00:00", "ended": None,
    "code": None, "progress": None, "cause": "", "next": "", "tail": ""}}, "last": {"sign": rid}}), encoding="utf-8")
f = make(FakeWx(sig=dict(TENCENT)), folder=folder)
s = f["s"]
info = s.run_info(rid)
check("重启：那次运行变 failed「控制台重启，这一步没跑完」", info and info["state"] == "failed" and info["cause"] == "控制台重启，这一步没跑完", info)
check("重启：current None", s.current() is None)
check("重启：写回状态文件", json.loads((folder / "setup-state.json").read_text())["runs"][rid]["state"] == "failed")
check("重启：sign 显示这个原因", by_key(s)["sign"]["cause"] == "控制台重启，这一步没跑完")
check("重启：能再跑", wait(s, s.run("read", "check"))["state"] == "ok")

# —— 日志：只留 50 份、主目录换成 ~、台北时间 ——
set_keys({"db1": "k"})  # 有密钥，steps() 才现查读消息（下面测缓存）
f = make()
s = f["s"]
ids = []
for _ in range(55):
    ids.append(s.run("read", "check"))
    wait(s, ids[-1])
check("run_id：台北时间 + 步骤", ids[0] == "20261213-000000-read", ids[0])
check("run_id：同秒加 -2", ids[1] == "20261213-000000-read-2" and len(set(ids)) == 55, ids[:3])
logs = sorted(p.stem for p in (s.folder / "setup-log").glob("*.log"))
check("只留 50 份", len(logs) == 50 and set(logs) == set(ids[-50:]), len(logs))
check("剪掉的运行也查不到了", s.run_info(ids[0]) is None and s.log_text(ids[0]) is None)
text = s.log_text(ids[-1])
lines = text.splitlines()
check("日志开头：台北时间", lines[0] == "开始 2026-12-13 00:00:00", lines[:2])
check("日志第二行：步骤 · 按钮", lines[1] == "步骤 读到消息 · 再读一次", lines[1])
check("日志结尾：结束 · 退出码", lines[-1] == "结束 2026-12-13 00:00:00 · 退出码 0", lines[-1])
check("日志：主目录换成 ~", str(HOME) not in text and os.path.realpath(HOME) not in text and "~/.venv/bin/wechat-cli" in text, text)
check("日志：认不得的 run 是 None", s.log_text("../../etc/passwd") is None and s.log_text("nope") is None)
check("日志：started / ended 是台北时间", (s.run_info(ids[-1])["started"], s.run_info(ids[-1])["ended"]) == ("2026-12-13 00:00:00",) * 2)
sess = f["sessions"]
s.steps()
n = len(sess.calls)
s.steps()
check("读消息缓存住了", len(sess.calls) == n, sess.calls)
wait(s, s.run("read", "check"))
s.steps()
check("跑完一次「再读一次」就作废缓存", len(sess.calls) == n + 2, len(sess.calls))

# 运行线程里的异常记成 failed，不往外抛；tail 去敏
f = make(sessions=Sessions(error=RuntimeError("炸了 wxid_abcdefg123 " + str(HOME))))
info = wait(f["s"], f["s"].run("read", "check"))
check("线程里出错：运行 failed", info["state"] == "failed" and info["cause"], info)
check("线程里出错：tail 去敏", "wxid_abcdefg123" not in info["tail"] and str(HOME) not in info["tail"], info["tail"])

# —— 一键更新 ——
f = make(FakeWx(version="4.1.11", sig=dict(TENCENT)))
s, wx, priv = f["s"], f["wx"], f["priv"]
saved_logname = os.environ.get("LOGNAME")
os.environ["LOGNAME"] = "spoofed_logname"
try:
    info = wait(s, s.run("wechat", "update"))
finally:
    if saved_logname is None:
        os.environ.pop("LOGNAME", None)
    else:
        os.environ["LOGNAME"] = saved_logname
check("更新：运行 ok", info["state"] == "ok" and info["code"] == 0, info)
check("更新：进度", info["progress"] == {"done": 3, "total": 3}, info["progress"])
order = [c for c in wx.calls if c in ("download", "verify_package", "privileged", "detach", "open_wechat")]
check("更新：先后", order == ["download", "verify_package", "privileged", "detach", "open_wechat"], wx.calls)
cmd, prompt = priv.commands[0]
check("更新：替换命令（owner 用 pwd 不用 LOGNAME）", shlex.split(cmd) == [sys.executable, "-I", str(PROJ / "wechat_privileged.py"), "replace", str(wx.mount / "WeChat.app"),
                                     "/Applications/WeChat.app", str(HOME / ".Trash"), OWNER], cmd)
check("更新：密码框说明", prompt == "微信监控转发要更新微信", prompt)
check("更新：删了下载", not list((s.folder / "downloads").glob("*")))
check("更新：appmgmt ok", by_key(s)["appmgmt"]["state"] == "ok")
check("更新：install 一样走", wait(s, s.run("wechat", "install"))["state"] == "ok")

f = make(FakeWx(version="4.1.11", verify_error=wechat_wxapp.PackageError(check="team")))
s, wx = f["s"], f["wx"]
info = wait(s, s.run("wechat", "update"))
check("校验没过：运行 failed、原因是它的消息", info["state"] == "failed" and info["cause"] == str(wx.verify_error), info)
check("校验没过：privileged 没被调", "privileged" not in wx.calls and "download" in wx.calls, wx.calls)
check("校验没过：下载目录是空的", not list((s.folder / "downloads").glob("*")))
st = by_key(s)
check("校验没过：wechat 显示失败和原因", (st["wechat"]["state"], st["wechat"]["cause"]) == ("failed", str(wx.verify_error)), st["wechat"])

f = make(FakeWx(version="4.1.11", pid=123, quits=False))
s, wx = f["s"], f["wx"]
info = wait(s, s.run("wechat", "update"))
check("退不掉微信：更新 failed「请先手动退出微信」", info["state"] == "failed" and info["cause"] == "请先手动退出微信", info)
check("退不掉微信：没替换、卸载了、删了下载",
      "privileged" not in wx.calls and "detach" in wx.calls and not list((s.folder / "downloads").glob("*")), wx.calls)

f = make(FakeWx(version="4.1.11", open_error=OSError("打开微信失败（找不到）")))
s = f["s"]
rid = s.run("wechat", "update")
info = wait(s, rid)
check("更新后打不开微信：运行仍 ok，记一行", info["state"] == "ok" and "打开微信失败" in s.log_text(rid), info)

f = make(FakeWx(version="4.1.11"))
f["priv"].code, f["priv"].output = 1, "ditto: /Applications/.WeChat.app.new: No space left on device\n"
info = wait(f["s"], f["s"].run("wechat", "update"))
check("替换失败：运行 failed、退出码 1、没打开微信", info["state"] == "failed" and info["code"] == 1 and "open_wechat" not in f["wx"].calls, info)
check("替换失败：appmgmt 不算 ok", by_key(f["s"])["appmgmt"]["state"] == "unknown")

# —— attention ——
set_keys({"db1": "k"})
f = make(FakeWx(sig=dict(TENCENT)))
s = f["s"]
s.steps()
check("attention：完成前后", s.done() is True and s.attention() is False)
f["wx"].files = "denied"
s.steps()
check("attention：完成过、现在不 done → True", s.done() is False and s.attention() is True)
check("summary 带 attention", s.summary() == {"done": False, "attention": True, "translocated": False}, s.summary())

# 控制台重启后、第一轮现查跑完之前：「还没查」done 是 None，也不算需要处理（菜单栏不该每次启动都亮 !）
f2 = make(FakeWx(files="denied"), folder=s.folder)
check("重启后还没查：summary done 为 None 且不报 attention", f2["s"].summary() == {"done": None, "attention": False, "translocated": False},
      f2["s"].summary())
f2["s"].steps()
check("重启后查完、确实不完成：done False、attention True",
      f2["s"].summary() == {"done": False, "attention": True, "translocated": False}, f2["s"].summary())
f2 = make(FakeWx(), folder=s.folder)
f2["s"].steps()
check("重启后查完、都好：done True、attention False",
      f2["s"].done() is True and f2["s"].attention() is False and f2["s"].summary()["done"] is True)
os.environ["WEEXPORTER_APP"] = "/private/var/folders/xy/T/AppTranslocation/ABCD/d/微信监控转发.app"
check("summary translocated", s.summary()["translocated"] is True)
os.environ.pop("WEEXPORTER_APP")

# —— app 新版本 ——
REL = "https://github.com/Ray-hola/WeExporter/releases/tag/v1.2.0"
f = make(fetch=Fetch({"tag_name": "v1.2.0", "html_url": REL}))
s, fetch = f["s"], f["fetch"]
check("app_update(cached_only=True)：冷缓存回 None，绝不调 fetch",
      s.app_update(cached_only=True) is None and fetch.calls == [], fetch.calls)
check("app_update：有新版本", s.app_update() == {"latest": "1.2.0", "url": REL}, s.app_update())
check("app_update：同一天只问一次、问的是 GitHub API", fetch.calls == ["https://api.github.com/repos/Ray-hola/WeExporter/releases/latest"], fetch.calls)
check("app_update(cached_only=True)：新鲜缓存直接回新版本，不调 fetch",
      s.app_update(cached_only=True) == {"latest": "1.2.0", "url": REL} and len(fetch.calls) == 1, fetch.calls)
# _net_lock 被后台刷新线程占着（模拟启动时联网慢）时，cached_only=True 也绝不等 _net_lock
net_held, net_release, fast_result = threading.Event(), threading.Event(), []
def hold_net_lock():
    with s._net_lock:
        net_held.set()
        net_release.wait(5)
t_net = threading.Thread(target=hold_net_lock, daemon=True)
t_net.start()
net_held.wait(2)
try:
    t0_cached = time.monotonic()
    fast_result.append(s.app_update(cached_only=True))
    elapsed_cached = time.monotonic() - t0_cached
finally:
    net_release.set()
    t_net.join(2)
check("app_update(cached_only=True)：_net_lock 被占着也立刻返回，不阻塞",
      fast_result == [{"latest": "1.2.0", "url": REL}] and elapsed_cached < 0.5 and len(fetch.calls) == 1,
      (fast_result, elapsed_cached))
f["now"].t += 86401
check("app_update(cached_only=True)：缓存过期回 None，仍绝不调 fetch",
      s.app_update(cached_only=True) is None and len(fetch.calls) == 1, fetch.calls)
s.app_update()
check("app_update：过一天再问", len(fetch.calls) == 2, fetch.calls)
check("app_update：别的网站 → None", make(fetch=Fetch({"tag_name": "v1.2.0", "html_url": "https://evil.example/Ray-hola/WeExporter/releases/"}))["s"].app_update() is None)
check("app_update：不比现在新 → None", make(fetch=Fetch({"tag_name": "v1.0.0", "html_url": REL}))["s"].app_update() is None)
check("app_update：回的不是 JSON 对象 → None", make(fetch=Fetch(["x"]))["s"].app_update() is None)
f = make(fetch=Fetch(error=OSError("断网")))
check("app_update：fetch 抛错 → None", f["s"].app_update() is None and f["s"].app_update() is None)
check("app_update：失败也缓存", len(f["fetch"].calls) == 1, f["fetch"].calls)

# —— R6 并发竞态：运行收尾（_finish）作废 _read 后，在途的旧 _read_check 不能把过期失败写回缓存 ——
set_keys({"db1": "k"})
race_entered, race_release = threading.Event(), threading.Event()
race_calls = [0]
def race_sessions(wechat_cli, limit=50):
    race_calls[0] += 1
    if race_calls[0] == 1:  # 旧的 _read_check：卡住直到运行收尾，然后报旧错
        race_entered.set()
        race_release.wait(5)
        raise pipeline.PipelineError("无法解密旧库")
    return [{"username": "wxid_abc"}]
f_race = make(FakeWx(pid=123), sessions=race_sessions)
s_race = f_race["s"]
stale_steps = []
t_poll = threading.Thread(target=lambda: stale_steps.append(s_race.steps()), daemon=True)
t_poll.start()
check("R6 竞态：旧 _read_check 已进入 list_sessions", race_entered.wait(2))
# 后台跑一次动作并收尾（例如 sign/quit），_finish 会把 _read 置 None 并递增 _read_gen
rid_race = s_race.run("sign", "quit")
check("R6 竞态：后台动作在旧 _read_check 返回前完成收尾", wait(s_race, rid_race)["state"] == "ok")
race_release.set()
t_poll.join(2)
check("R6 竞态：旧 _read_check 返回后不会把过期错误写回 _read 缓存", s_race._read is None, s_race._read)
st_after_race = by_key(s_race)
check("R6 竞态：紧接着下一次 steps() 立刻重查并恢复 ok / done=True（不等 60 秒）",
      st_after_race["read"]["state"] == "ok" and s_race.done() is True and race_calls[0] == 2,
      (st_after_race["read"], s_race.done(), race_calls))

# —— 状态文件写不进去（_save 抛 OSError）：__init__ 收尾旧运行、steps() 记 completed_at、_cached 都不崩；_new_run 仍报错 ——
set_keys({"db1": "k"})
ro_dir = tmpdir()
rid_ro = "20261213-000000-sign"
(ro_dir / "setup-state.json").write_text(json.dumps({"runs": {rid_ro: {
    "run_id": rid_ro, "step": "sign", "action": "resign", "state": "running", "started": "2026-12-13 00:00:00",
    "ended": None, "code": None, "progress": None, "cause": "", "next": "", "tail": ""}}, "last": {"sign": rid_ro}}), encoding="utf-8")
(ro_dir / "setup-state.json.tmp").mkdir()  # 让 _save() 的 os.open(tmp, O_WRONLY|O_CREAT) 必然抛 IsADirectoryError (OSError)
f_ro = make(FakeWx(sig=dict(TENCENT)), fetch=Fetch({"tag_name": "v1.2.0", "html_url": REL}), folder=ro_dir)
s_ro = f_ro["s"]
check("_save OSError：__init__ 处理遗留 running 记录不崩，内存状态已改 failed",
      s_ro.run_info(rid_ro)["state"] == "failed", s_ro.run_info(rid_ro))
st_ro = by_key(s_ro)
check("_save OSError：steps() 首次写 completed_at 与 official() 缓存都不崩，done 为 True",
      st_ro["read"]["state"] == "ok" and s_ro.done() is True, st_ro)
check("_save OSError：app_update() 和 report() 也不崩",
      s_ro.app_update() == {"latest": "1.2.0", "url": REL} and "微信监控转发 诊断报告" in s_ro.report())
check("_save OSError：run() 走 _new_run 仍抛 OSError（让 POST /api/setup-run 回 400）",
      raises(lambda: s_ro.run("read", "check"), OSError))

# —— 诊断报告 ——
f = make(FakeWx(sig=dict(TENCENT)), sessions=Sessions(error=pipeline.PipelineError("读取微信数据失败：" + str(HOME) + "/x wxid_secret99")))
s = f["s"]
wait(s, s.run("read", "check"))
report = s.report()
titles = ["完全磁盘访问权限", "App 管理权限", "微信", "重新签名微信", "打开并登录微信", "提取数据库密钥", "读到消息"]
check("报告：每一步一行", all(f"{i}. {t}：" in report for i, t in enumerate(titles, 1)), report)
check("报告：没有临时 HOME", str(HOME) not in report and os.path.realpath(HOME) not in report and "wxid_secret99" not in report, report)
check("报告：带读消息那次的日志", "—— 读到消息（read）——" in report and "步骤 读到消息 · 再读一次" in report, report)
check("报告：环境", "App 版本：1.0.0" in report and "微信版本：4.2.1" in report and "签名：腾讯签名" in report, report)

check("线程里没有漏出来的异常", LEAKED == [], LEAKED)
summary()
