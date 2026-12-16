"""设置向导的核心：七步怎么判、动作怎么跑（一次一步，后台线程）、每次运行的日志、一个小状态文件。

控制台（weexporter_web）在 /api/setup* 上用 Setup；页面（web/js/setup.js）照 steps() 每项的字段画：
key、title、state、summary、cause、next、action（空 = 没有按钮）、action_label、blocked_by、run_id。

- steps() 每次现查（几个很快的子进程：codesign、pgrep、ps）。腾讯官网版本、app 新版本按天缓存在状态文件里；
  「读到消息」要起 wechat-cli，缓存 60 秒（运行时页面每秒取一次），每次运行跑完就作废。
- run() 起后台线程跑一个动作，同时只跑一个。每次运行一份日志 setup-log/<run_id>.log（只留最近 50 份）：
  开头两行、中间是输出（要管理员密码的命令由 pipeline.run_privileged 接在后面）、结尾一行退出码。
  跑完用 wechat_diagnose.recognize 认原因。
- 状态文件 setup-state.json（600）：运行记录、App 管理权限的结论、连续提到 0 个密钥的次数、第一次设置完成的时间、
  两个联网结果的缓存。

wx 默认是 wechat_wxapp（测试换成同名函数的假对象）；privileged / sessions 不传就用 wechat_pipeline 里的，调用时才取
（提取密钥走 wechat_keys + run_privileged；init 形参仅留作兼容）。fetch 只给 app_update 用：fetch(url) -> dict，GET 那个 GitHub API 地址、回解析好的 JSON（默认 github_json）。
它和 wechat_wxapp 的 fetch（回 urllib 那样的响应）不是一回事，别混着传。
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import platform
import pwd
import re
import shlex
import sys
import threading
import time
import urllib.request

import wechat_diagnose
import wechat_keys
import wechat_pipeline as pipeline
from wechat_records import TAIPEI
import wechat_wxapp

HERE = Path(__file__).resolve().parent
VERSION_FILE = HERE / "VERSION"
PRIVILEGED = HERE / "wechat_privileged.py"
STEPS = ("disk", "appmgmt", "wechat", "sign", "login", "keys", "read")
TITLES = {"disk": "完全磁盘访问权限", "appmgmt": "App 管理权限", "wechat": "微信", "sign": "重新签名微信",
          "login": "打开并登录微信", "keys": "提取数据库密钥", "read": "读到消息"}
# 每个按钮：(步骤, 动作) → 按钮上的字。open 是不记日志的即时动作（Setup.open），其余走 Setup.run
LABELS = {("disk", "open"): "打开设置", ("appmgmt", "open"): "打开设置", ("wechat", "update"): "一键更新",
          ("wechat", "install"): "一键安装", ("sign", "resign"): "重新签名", ("sign", "quit"): "先退出微信",
          ("login", "open"): "打开微信", ("keys", "extract"): "提取密钥", ("read", "check"): "再读一次"}
KEEP_LOGS = 50
DAY = 86400  # 官网版本、app 新版本最多一天查一次
READ_TTL = 60  # 「读到消息」的现查结果缓存多久
REPORT_LINES, REPORT_CHARS = 200, 20000  # 诊断报告里每步的日志只带最后这么多
RELEASES_API = "https://api.github.com/repos/Ray-hola/WeExporter/releases/latest"
RELEASES_PAGE = "https://github.com/Ray-hola/WeExporter/releases/"
TAG = re.compile(r"v?(\d+(?:\.\d+)*)")
RUN_ID = re.compile(r"\d{8}-\d{6}-[a-z]+(?:-\d+)?")
BUSY = "已经有一步在运行，等它跑完"
RESTARTED = "控制台重启，这一步没跑完"
QUIT_FAILED = "请先手动退出微信"
# 固定原因：从 recognize 拿，文字只在 wechat_diagnose 一处
DISK_CAUSE = wechat_diagnose.recognize("disk", "PermissionError")
APPMGMT_CAUSE = wechat_diagnose.recognize("appmgmt", "Operation not permitted: /Applications/WeChat.app")
NO_KEYS_CAUSE = wechat_diagnose.recognize("keys", "提取到 0 个数据库密钥")["cause"]


class SetupBusy(ValueError):
    """已经有一步在运行。控制台把它映射成 409，要在 ValueError 之前接。"""


class _Fail(Exception):
    """运行里原因已知的失败：cause、next 直接给人看，不靠 recognize 认。"""

    def __init__(self, cause: str, next_: str = ""):
        super().__init__(cause)
        self.cause, self.next = cause, next_


def app_version() -> str:
    """项目根目录 VERSION 里的版本号；读不到是空字符串。"""
    try:
        return VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def github_json(url: str) -> dict:
    """app_update 默认的 fetch：GET GitHub API（20 秒超时，最多读 1 MB），回解析好的 JSON。只连 api.github.com。"""
    if not url.startswith("https://api.github.com/"):
        raise OSError("只连 GitHub API")
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "WeExporter"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read(1 << 20))


def _taipei(ts: float) -> str:
    return datetime.fromtimestamp(ts, TAIPEI).strftime("%Y-%m-%d %H:%M:%S")


def _num(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _tilde(text: str) -> str:
    """主目录换成 ~（原样、realpath、NFC / NFD 几种写法，长的先换；见 wechat_diagnose._homes）。"""
    for home in wechat_diagnose._homes(None):
        text = text.replace(home, "~")
    return text


def _owner() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


class Setup:
    def __init__(self, folder: Path, cli_bin, *, wx=wechat_wxapp, privileged=None, init=None, sessions=None,
                 fetch=None, now=time.time):
        """folder 放状态文件、日志、下载；cli_bin 是无参函数，回 wechat-cli 的路径（每次用时才问，设置可能改了）。"""
        del init  # 提取密钥已改走 wechat_keys + run_privileged；保留关键字参数兼容既有调用方
        self.folder = Path(folder)
        self.cli_bin, self.wx, self.fetch, self.now = cli_bin, wx, fetch, now
        self._privileged, self._sessions = privileged, sessions
        self.state_file = self.folder / "setup-state.json"
        self.log_dir = self.folder / "setup-log"
        self.downloads = self.folder / "downloads"
        self._lock = threading.RLock()  # 管 self._state 和 self._running
        self._net_lock = threading.Lock()  # 官网版本、app 新版本：同时只查一次
        self._read_lock = threading.Lock()  # 「读到消息」：同时只起一个 wechat-cli
        self._running = None  # 正在跑的那次运行（就是 self._state["runs"] 里的那个 dict）
        self._read = None  # 「读到消息」的缓存：(时间, 错误文字；None 是读到了)
        self._read_gen = 0  # 每次运行收尾加 1：在途的旧 _read_check 不能把过期结果写回缓存
        self._checked = None  # 最近一次 steps() 现查的结论 {key: state}（不叠 running），done() 用
        had_state_file = self.state_file.exists()
        self._state = self._load()
        # 上次控制台退出时还在跑的（app 退出、密码框还开着）：不能一直挂在「进行中」
        stale = [r for r in self._state["runs"].values() if r.get("state") == "running"]
        for rec in stale:
            rec.update(state="failed", ended=_taipei(self.now()), cause=RESTARTED, next="需要的话再点一次")
            self._append(rec, f"结束 {rec['ended']} · {RESTARTED}")
        cur_ver = app_version()
        prev_ver = self._state.get("last_app_version")
        ver_changed = isinstance(prev_ver, str) and bool(prev_ver) and bool(cur_ver) and prev_ver != cur_ver
        if ver_changed:
            for k in ("appmgmt_ok", "appmgmt_ok_version", "appmgmt_failed", "appmgmt_run"):
                self._state.pop(k, None)
        if cur_ver:
            self._state["last_app_version"] = cur_ver
        if stale or ver_changed or (had_state_file and bool(cur_ver) and prev_ver != cur_ver):
            with self._lock:
                try:
                    self._save()
                except OSError:
                    pass

    # —— 状态文件 ——
    def _load(self) -> dict:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        data = data if isinstance(data, dict) else {}
        for key in ("runs", "last"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
        data["runs"] = {k: v for k, v in data["runs"].items() if isinstance(v, dict) and RUN_ID.fullmatch(k)}
        return data

    def _save(self) -> None:
        """整份写回（先写临时文件再换，600）。调用方拿着 self._lock。"""
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_name(self.state_file.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self._state, f, ensure_ascii=False)
        os.chmod(tmp, 0o600)  # 已经在的 tmp，O_CREAT 不改它的权限
        os.replace(tmp, self.state_file)

    def _last(self, step: str) -> dict | None:
        """这一步最近一次运行的记录（剪掉了就是 None）。"""
        return self._state["runs"].get(self._state["last"].get(step))

    # —— 七步 ——
    def steps(self) -> list[dict]:
        wx, st = self.wx, self._state
        out = {k: {"key": k, "title": TITLES[k], "state": "unknown", "summary": "", "cause": "", "next": "", "action": "",
                   "action_label": "", "blocked_by": [], "run_id": None} for k in STEPS}

        def put(key, state, summary, action="", cause=None, label=""):
            out[key].update(state=state, summary=summary, action=action, action_label=label or LABELS.get((key, action), ""))
            if cause:
                out[key].update(cause=cause["cause"], next=cause["next"])

        # 1 完全磁盘访问：列得出微信的数据目录
        try:
            os.listdir(wx.files_dir())
            put("disk", "ok", "能读到微信的数据目录")
        except PermissionError:
            put("disk", "todo", "读不到微信的数据目录", "open", DISK_CAUSE)
        except OSError:
            put("disk", "unknown", "微信还没登录过，登录后再查", "open")

        # 2 App 管理：事先查不了，看重签、更新的结果（同一时刻的两条按失败算）；ad-hoc 升级后 cdhash 变了要按当前版本复核
        cur_ver = app_version()
        with self._lock:
            last_ver = st.get("last_app_version")
            if isinstance(last_ver, str) and last_ver and cur_ver and last_ver != cur_ver:
                for k in ("appmgmt_ok", "appmgmt_ok_version", "appmgmt_failed", "appmgmt_run"):
                    st.pop(k, None)
                st["last_app_version"] = cur_ver
                try:
                    self._save()
                except OSError:
                    pass
                last_ver = cur_ver
            ok_ver = st.get("appmgmt_ok_version")
            raw_ok = _num(st.get("appmgmt_ok"))
            ok_at = raw_ok if (ok_ver == cur_ver or (ok_ver is None and (not last_ver or last_ver == cur_ver))) else None
            failed_at = _num(st.get("appmgmt_failed"))
            failed_run = st.get("appmgmt_run") if st.get("appmgmt_run") in st["runs"] else None
        if failed_at is not None and (ok_at is None or failed_at >= ok_at):
            put("appmgmt", "failed", "macOS 不让改微信", "open", APPMGMT_CAUSE)
            out["appmgmt"]["run_id"] = failed_run
        elif ok_at is not None:
            put("appmgmt", "ok", "重签或更新微信成功过")
        else:
            put("appmgmt", "unknown", "事先查不了：重签或更新微信成功一次就算通过", "open")

        # 6、7 先算：4、5 要看有没有能用的密钥
        inst = wx.installed()
        version = inst["version"] if inst else None
        count = self._key_count()
        zero_runs = _num(st.get("zero_keys")) or 0
        if count and count > 0:
            put("keys", "ok", f"有 {count} 个数据库密钥")
        elif count == 0 or zero_runs >= 1:
            put("keys", "failed", "提取到 0 个数据库密钥", "extract", wechat_diagnose.recognize(
                "keys", "提取到 0 个数据库密钥", repeat=zero_runs >= 2, wechat_version=version), "再试一次")
        else:
            put("keys", "todo", "还没提取数据库密钥", "extract")
        if out["keys"]["state"] != "ok":  # 没有能用的密钥一定读不出来：不起 wechat-cli，等第 6 步（R22）
            put("read", "todo", "先提取密钥", "check")
            out["read"]["blocked_by"] = ["keys"]
        elif (error := self._read_check()) is None:
            put("read", "ok", "能读到会话列表", "check")
        else:
            put("read", "failed", "读不到会话列表", "check", wechat_diagnose.recognize("read", error))
        have_data = out["keys"]["state"] == "ok" and out["read"]["state"] == "ok"
        if out["keys"]["state"] == "ok" and not have_data:
            put("keys", "ok", out["keys"]["summary"], "extract")  # 有密钥却读不出来（换了账号）：留着重新提取的按钮

        # 3 微信：装了、不比官网旧（比官网旧不挡后面）
        if not inst:
            put("wechat", "todo", "还没装微信", "install")
        else:
            official = self.official()
            if official and wx.older(version, official["version"]):
                put("wechat", "todo", f"你的是 {version}，腾讯官网是 {official['version']}", "update")
            elif not official:
                put("wechat", "ok", "查不到腾讯最新版本")
            else:
                put("wechat", "ok", f"已装 {version}，不比腾讯官网旧")

        # 4 重签：entitlements 里有 get-task-allow
        pid = wx.running_pid()
        if wx.signature().get("task_allow"):
            put("sign", "ok", "微信已重签，能读它的内存")
        elif have_data:
            put("sign", "skip", "以后提取密钥时再签")
        elif pid is not None:
            put("sign", "todo", "重签前要先退出微信", "quit")
        else:
            put("sign", "todo", "提取密钥前要对微信重新签名", "resign")

        # 5 登录：微信在跑，这次启动后当前账号的数据库有写入
        if have_data:
            put("login", "skip", "不需要")
        elif pid is not None and wx.written_since(wx.current_account(), wx.started_at(pid)):
            put("login", "ok", "微信在运行，这次登录后有写入")
        elif pid is not None:
            put("login", "todo", "微信开着，还没看到这次登录后的写入：扫码登录、点开几个聊天", "open")
        else:
            put("login", "todo", "打开微信，扫码登录", "open")

        # 没装微信，第 4、5、6 步都等第 3 步（R21）；第 6 步还要第 4、5 步通过。没按钮的步骤不挡什么
        need_wechat = [] if inst else ["wechat"]
        for key in ("sign", "login"):
            if out[key]["action"]:
                out[key]["blocked_by"] = list(need_wechat)
        if out["keys"]["action"]:
            out["keys"]["blocked_by"] = need_wechat + [k for k in ("sign", "login") if out[k]["state"] != "ok"]

        checked = {k: out[k]["state"] for k in STEPS}
        running = self._running
        for key in STEPS:
            step, last = out[key], self._last(key)
            if last:
                step["run_id"] = last.get("run_id")
            if running and running.get("step") == key:
                step.update(state="running", run_id=running["run_id"])
            # 没通过的步骤（以及磁盘虽有旧密钥但读不出当前账号数据时的第 6 步），最近一次运行失败了就显示那次的原因。
            # 「先退出微信」没退掉，但用户后来自己退了：那条原因就不挂了；没密钥时读不出来是意料之中，「读到消息」保持 todo
            elif (last and last.get("state") == "failed"
                  and (step["state"] in ("todo", "failed") or (key == "keys" and not have_data))
                  and not (last.get("action") == "quit" and pid is None)
                  and not (key == "read" and checked["keys"] != "ok")):
                step.update(state="failed", cause=last.get("cause") or "", next=last.get("next") or "")

        with self._lock:
            self._checked = checked
            if self.done() and not st.get("completed_at"):
                st["completed_at"] = self.now()
                try:
                    self._save()
                except OSError:
                    pass
        return [out[k] for k in STEPS]

    def _key_count(self) -> int | None:
        """KEYS_FILE 里有几个密钥；文件不在是 None，在但读不出来算 0。"""
        try:
            os.lstat(pipeline.KEYS_FILE)
        except FileNotFoundError:
            return None
        except OSError:
            return 0
        return wechat_keys.key_count(pipeline.KEYS_FILE)

    def _read_check(self) -> str | None:
        """读一次会话列表（缓存 READ_TTL 秒）：读到了是 None，否则是错误文字。"""
        with self._read_lock:
            with self._lock:
                cached, gen = self._read, self._read_gen
            if cached and 0 <= self.now() - cached[0] < READ_TTL:
                return cached[1]
            try:
                (self._sessions or pipeline.list_sessions)(self.cli_bin(), limit=1)
                error = None
            except Exception as e:  # 常见的是 PipelineError；别的（cli_bin 出错之类）也是读不到，不能让 steps() 整个挂掉
                error = str(e) or type(e).__name__
            with self._lock:
                if self._read_gen == gen:
                    self._read = (self.now(), error)
            return error

    def done(self) -> bool:
        """设置完成：第 1、6、7 步现查都通过（用最近一次 steps() 的结果，不叠 running）。"""
        c = self._checked
        return bool(c) and all(c[k] == "ok" for k in ("disk", "keys", "read"))

    def attention(self) -> bool:
        """设置完成过，现在又不完成了（权限掉了、换了账号读不出来）。
        还没现查过（控制台刚起、第一轮检查没跑完）不算：不然每次启动菜单栏都先亮一下「需要处理」。"""
        return self._checked is not None and bool(self._state.get("completed_at")) and not self.done()

    def summary(self) -> dict:
        """给 /api/state：只看缓存，不起子进程。第一轮 steps() 跑完前 done 是 None。"""
        with self._lock:
            done = None if self._checked is None else self.done()
            attention = self.attention()
        return {"done": done, "attention": attention,
                "translocated": "/AppTranslocation/" in os.environ.get("WEEXPORTER_APP", "")}

    def start(self, every: float = 300) -> None:
        """后台每 every 秒现查一次（先马上查一次），让 summary() 跟得上；顺手把 app 新版本的缓存也备好。"""
        def loop():
            while True:
                try:
                    self.steps()
                    self.app_update()
                except Exception:  # 下一轮再查；页面取 /api/setup 时会现查，看得到具体哪步不对
                    pass
                time.sleep(every)
        threading.Thread(target=loop, name="setup-refresh", daemon=True).start()

    # —— 微信、联网 ——
    def wechat_info(self) -> dict:
        inst = self.wx.installed()
        official = self.official()
        signature = None
        if inst:
            sig = self.wx.signature()
            signature = ("tencent" if sig.get("team") == wechat_wxapp.TEAM_ID
                         else "adhoc+task_allow" if sig.get("task_allow") else "adhoc")
        return {"version": inst["version"] if inst else None,
                "official": {"version": official["version"], "size": official["size"]} if official else None,
                "signature": signature}

    def _cached(self, key: str, get):
        """按天缓存在状态文件里；get() 失败也缓存成 None，不抛。"""
        with self._net_lock:
            entry = self._state.get(key)
            if isinstance(entry, dict) and 0 <= self.now() - (_num(entry.get("at")) or 0) < DAY:
                return entry.get("value")
            try:
                value = get()
            except Exception:  # 网络、对方改版：都当查不到
                value = None
            with self._lock:
                self._state[key] = {"at": self.now(), "value": value}
                try:
                    self._save()
                except OSError:
                    pass
            return value

    def official(self) -> dict | None:
        """腾讯官网的微信：{"version", "url", "size"}；查不到是 None。"""
        return self._cached("official", self.wx.official_latest)

    def _release(self) -> dict | None:
        data = (self.fetch or github_json)(RELEASES_API)
        tag, url = data.get("tag_name"), data.get("html_url")
        m = TAG.fullmatch(tag) if isinstance(tag, str) else None
        if not m or not isinstance(url, str) or not url.startswith(RELEASES_PAGE):
            return None
        return {"latest": m.group(1), "url": url}

    def app_update(self, cached_only: bool = False) -> dict | None:
        """GitHub 上有比 VERSION 新的发行版：{"latest", "url"}；没有、查不到是 None。
        缓存的是查到的发行版，比没比现在新每次现比（装了新版本当天就不再提示）。cached_only=True 只读缓存，不等联网锁、不发请求。"""
        if cached_only:
            with self._lock:
                entry = self._state.get("app_release")
                at = _num(entry.get("at")) if isinstance(entry, dict) else None
                raw = entry.get("value") if at is not None and 0 <= self.now() - at < DAY else None
                release = dict(raw) if isinstance(raw, dict) else None
        else:
            raw = self._cached("app_release", self._release)
            release = dict(raw) if isinstance(raw, dict) else None
        if (release and isinstance(release.get("latest"), str) and isinstance(release.get("url"), str)
                and wechat_wxapp.older(app_version(), release["latest"])):
            return {"latest": release["latest"], "url": release["url"]}
        return None

    # —— 即时动作 ——
    def open(self, step: str) -> None:
        """打开系统设置那一页 / 打开微信。不记日志；打不开抛 OSError。"""
        if step in ("disk", "appmgmt"):
            self.wx.open_pane(step)
        elif step == "login":
            self.wx.open_wechat()
        else:
            raise ValueError("没有这个操作")

    # —— 运行 ——
    def run(self, step: str, action: str) -> str:
        if action == "open" or (step, action) not in LABELS:
            raise ValueError("没有这个操作")
        if self._running:
            raise SetupBusy(BUSY)
        if step in ("sign", "keys") and not self.wx.installed():  # R21；read/check 不设前置（控制台的测试靠它）
            raise ValueError("先装好微信（第 3 步）")
        if step == "wechat" and not self.official():
            raise ValueError("查不到腾讯最新版本，到官网下载")
        if action == "resign" and self.wx.running_pid() is not None:
            raise ValueError("请先退出微信")
        if step == "keys":
            states = {s["key"]: s["state"] for s in self.steps()}
            if states["sign"] != "ok" or states["login"] != "ok":
                raise ValueError("先完成第 4、5 步")
        with self._lock:
            if self._running:
                raise SetupBusy(BUSY)
            rec = self._new_run(step, action)
            self._running = rec
        threading.Thread(target=self._work, args=(rec,), name="setup-" + rec["run_id"], daemon=True).start()
        return rec["run_id"]

    def _new_run(self, step: str, action: str) -> dict:
        """登记一次运行、写日志开头、剪掉多的日志。调用方拿着 self._lock。"""
        now = self.now()
        base = datetime.fromtimestamp(now, TAIPEI).strftime("%Y%m%d-%H%M%S") + "-" + step
        # 同秒重名加 -2、-3…：接着现有最大的号往后排，别捡被剪掉的旧号（日志会对不上）
        n = 0
        for k in self._state["runs"]:
            if k == base:
                n = max(n, 1)
            elif k.startswith(base + "-") and k[len(base) + 1:].isdigit():
                n = max(n, int(k[len(base) + 1:]))
        run_id = base if n == 0 else f"{base}-{n + 1}"
        while run_id in self._state["runs"] or self._log_path(run_id).exists():
            n += 1
            run_id = f"{base}-{n + 1}"
        self.log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        started = _taipei(now)
        fd = os.open(self._log_path(run_id), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"开始 {started}\n步骤 {TITLES[step]} · {LABELS[(step, action)]}\n")
        rec = {"run_id": run_id, "step": step, "action": action, "state": "running", "started": started, "ended": None,
               "code": None, "progress": None, "cause": "", "next": "", "tail": ""}
        self._state["runs"][run_id] = rec
        self._state["last"][step] = run_id
        self._prune()
        self._save()
        return rec

    def _prune(self) -> None:
        """只留最近 KEEP_LOGS 次运行（按登记的先后），别的记录和日志都删；目录里认不得的日志也删。"""
        runs = self._state["runs"]
        for run_id in list(runs)[:-KEEP_LOGS]:
            del runs[run_id]
        for path in self.log_dir.glob("*.log"):
            if path.stem not in runs:
                try:
                    path.unlink()
                except OSError:
                    pass
        self._state["last"] = {k: v for k, v in self._state["last"].items() if v in runs}

    def _log_path(self, run_id: str) -> Path:
        return self.log_dir / f"{run_id}.log"

    def _append(self, rec: dict, line: str) -> None:
        """往这次运行的日志后面加一行。写不进去就算了（不能盖住真正的结果）。"""
        try:
            with open(self._log_path(rec["run_id"]), "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    def _raw_log(self, run_id: str) -> str:
        try:
            return self._log_path(run_id).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    def _progress(self, rec: dict, done: int, total: int) -> None:
        with self._lock:
            rec["progress"] = {"done": done, "total": total}

    def _work(self, rec: dict) -> None:
        """后台线程：跑这次运行，任何异常都记成失败，不往外抛。"""
        ok, code, fail = False, 1, None
        try:
            ok, code = getattr(self, "_do_" + rec["action"])(rec)
        except _Fail as e:
            fail = e
            self._append(rec, f"失败：{e.cause}")
        except wechat_wxapp.PackageError as e:
            fail = _Fail(str(e))
            self._append(rec, f"失败：{e}")
        except pipeline.PipelineError as e:
            # run_privileged 把 osascript 的 -128 换成了「已取消」：日志里记下原始信号，recognize 才认得出
            self._append(rec, "失败：已取消（密码框返回 -128）" if str(e) == "已取消" else f"失败：{e}")
        except Exception as e:
            self._append(rec, f"出错：{type(e).__name__}: {e}")
        finally:
            self._finish(rec, ok, code, fail)

    def _note_appmgmt(self, ok: bool, ts: float | None = None, run_id: str | None = None) -> None:
        """记下一次 App 管理权限结论（调用方拿着 self._lock）。成功时绑定当前 app_version()。"""
        stamp = self.now() if ts is None else ts
        cur_ver = app_version()
        if cur_ver:
            self._state["last_app_version"] = cur_ver
        if ok:
            self._state["appmgmt_ok"] = stamp
            self._state["appmgmt_ok_version"] = cur_ver
        else:
            self._state["appmgmt_failed"], self._state["appmgmt_run"] = stamp, run_id

    def clear_appmgmt(self) -> None:
        """应用升级后 ad-hoc cdhash 变化导致旧的 App 管理授权失效，重置回未确认状态。"""
        with self._lock:
            changed = any(k in self._state for k in ("appmgmt_ok", "appmgmt_ok_version", "appmgmt_failed", "appmgmt_run"))
            for k in ("appmgmt_ok", "appmgmt_ok_version", "appmgmt_failed", "appmgmt_run"):
                self._state.pop(k, None)
            cur_ver = app_version()
            if cur_ver and self._state.get("last_app_version") != cur_ver:
                self._state["last_app_version"] = cur_ver
                changed = True
            if changed:
                try:
                    self._save()
                except OSError:
                    pass

    def _finish(self, rec: dict, ok: bool, code: int, fail: _Fail | None) -> None:
        cause = nxt = tail = ""
        appmgmt = False
        try:
            if not ok:
                try:
                    inst = self.wx.installed()
                except Exception:
                    inst = None
                r = wechat_diagnose.recognize(rec["step"], self._raw_log(rec["run_id"]), code,
                                              repeat=(_num(self._state.get("zero_keys")) or 0) >= 2,
                                              wechat_version=inst["version"] if inst else None)
                cause, nxt, tail = r["cause"], r["next"], r["tail"]
                appmgmt = r["cause"] == APPMGMT_CAUSE["cause"]
                if fail:
                    cause, nxt = fail.cause, fail.next or nxt
        except Exception as e:  # 认原因本身出了错：也得把这次运行收尾
            cause = f"出错：{type(e).__name__}"
        finally:
            ended = self.now()
            self._append(rec, f"结束 {_taipei(ended)} · 退出码 {code}")
            with self._lock:
                rec.update(state="ok" if ok else "failed", ended=_taipei(ended), code=code, cause=cause, next=nxt, tail=tail)
                if ok and rec["action"] in ("update", "resign"):
                    self._note_appmgmt(True, ended)
                if appmgmt:
                    self._note_appmgmt(False, ended, rec["run_id"])
                self._running = None
                self._read = None  # 跑完任何一步都重新读一次消息
                self._read_gen += 1
                try:
                    self._save()
                except OSError:
                    pass

    # 各个动作：回 (成功没有, 退出码)；已知原因的失败抛 _Fail
    def _do_check(self, rec: dict) -> tuple:
        cli = self.cli_bin()
        self._append(rec, f"命令 {shlex.join(pipeline.cli_argv(cli))} sessions --limit 1")
        rows = (self._sessions or pipeline.list_sessions)(cli, limit=1)
        self._append(rec, f"读到会话列表（{len(rows)} 个会话）")
        return True, 0

    def _do_extract(self, rec: dict) -> tuple:
        acct = self.wx.current_account()
        if not acct:
            raise _Fail("找不到当前登录的微信账号目录", "先打开并登录微信（第 5 步）")
        db_dir = Path(acct) / "db_storage"
        command = wechat_keys.extract_command(_owner(), str(db_dir), sys.executable)
        self._append(rec, f"命令 {command}（要管理员密码）")
        code = (self._privileged or pipeline.run_privileged)(
            command, self._log_path(rec["run_id"]), "微信监控转发要提取微信数据库密钥")
        if code == 0:
            count = wechat_keys.key_count(pipeline.KEYS_FILE)
            if count > 0:
                with self._lock:
                    self._state["zero_keys"] = 0
                return True, 0
            if not wechat_diagnose.NO_KEYS.search(self._raw_log(rec["run_id"])):
                self._append(rec, "提取到 0 个数据库密钥")
        raw = self._raw_log(rec["run_id"])
        if wechat_diagnose.recognize("keys", raw, code)["cause"] == NO_KEYS_CAUSE:
            with self._lock:
                self._state["zero_keys"] = int(_num(self._state.get("zero_keys")) or 0) + 1
        return False, code

    def _privileged_run(self, rec: dict, args: list, prompt: str) -> int:
        command = shlex.join([sys.executable, "-I", str(PRIVILEGED), *args])
        self._append(rec, f"命令 {command}")
        return (self._privileged or pipeline.run_privileged)(command, self._log_path(rec["run_id"]), prompt)

    def _do_resign(self, rec: dict) -> tuple:
        code = self._privileged_run(rec, ["resign", str(wechat_wxapp.APP)], "微信监控转发要对微信重新签名")
        return code == 0, code

    def _do_quit(self, rec: dict) -> tuple:
        if not self.wx.quit_wechat():
            raise _Fail(QUIT_FAILED, "退出后再点一次")
        return True, 0

    def _clear_downloads(self) -> None:
        for path in self.downloads.glob("*"):
            try:
                path.unlink()
            except OSError:
                pass

    def _do_update(self, rec: dict) -> tuple:
        """下载 → 校验 → 退出微信 → 管理员脚本替换 → 卸载 → 删下载 → 打开微信。没装微信时也走这里（install）。"""
        wx, official = self.wx, self.official()
        if not official:
            raise _Fail("查不到腾讯最新版本", "到腾讯官网下载")
        version, size = official["version"], official["size"]
        dmg = self.downloads / f"WeChatMac_{version}.dmg"
        self._clear_downloads()
        try:
            self._append(rec, f"下载 {official['url']}（{size:,} 字节）")
            self._progress(rec, 0, size)
            wx.download(official["url"], dmg, size, lambda done, total: self._progress(rec, done, total))
            self._append(rec, "下载完成，校验安装包")
            mount = wx.verify_package(dmg, version)
            try:
                self._append(rec, f"安装包校验通过：微信 {version}，腾讯签名，已公证")
                if wx.running_pid() is not None:
                    self._append(rec, "退出微信")
                    if not wx.quit_wechat():
                        raise _Fail(QUIT_FAILED, "退出后再点一次")
                code = self._privileged_run(rec, ["replace", str(mount / "WeChat.app"), str(wechat_wxapp.APP),
                                                  str(Path.home() / ".Trash"), _owner()], "微信监控转发要更新微信")
            finally:
                wx.detach(mount)
        finally:
            self._clear_downloads()
        if code != 0:
            return False, code
        try:
            wx.open_wechat()
            self._append(rec, "已打开微信")
        except OSError as e:  # 更新本身成功了：只记一行，用户自己打开
            self._append(rec, f"{e}，请自己打开微信")
        return True, 0

    _do_install = _do_update

    # —— 给页面和报告 ——
    def run_info(self, run_id: str) -> dict | None:
        with self._lock:
            rec = self._state["runs"].get(run_id)
            if rec is None:
                return None
            info = {k: rec.get(k) for k in ("run_id", "step", "action", "state", "started", "ended", "code", "progress",
                                            "cause", "next")}
            info["progress"] = dict(info["progress"]) if isinstance(info["progress"], dict) else None
        info["tail"] = wechat_diagnose.safe(rec.get("tail") or "")
        return info

    def current(self) -> dict | None:
        rec = self._running
        return self.run_info(rec["run_id"]) if rec else None

    def log_text(self, run_id: str) -> str | None:
        """这次运行的日志全文，主目录换成 ~。不认得的 run_id（含 ../）、剪掉的都是 None。"""
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id) or run_id not in self._state["runs"]:
            return None
        try:
            return _tilde(self._log_path(run_id).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            return None

    def report(self) -> str:
        """诊断报告（wechat_diagnose.report，整份去敏）：环境、每一步、每步最近一次运行的日志（最后 200 行、2 万字）。"""
        steps = self.steps()
        info = self.wechat_info()
        states = {s["key"]: s["state"] for s in steps}
        facts = {"app_version": app_version(), "macos": platform.mac_ver()[0], "chip": platform.machine(),
                 "wechat_version": info["version"], "wechat_signature": info["signature"],
                 "permissions": {"disk": states["disk"], "appmgmt": states["appmgmt"]}}
        logs = {}
        for key in STEPS:
            last = self._last(key)
            text = self.log_text(last["run_id"]) if last else None
            if text:
                logs[key] = "\n".join(text.splitlines()[-REPORT_LINES:])[-REPORT_CHARS:]
        return wechat_diagnose.report(facts, steps, logs)
