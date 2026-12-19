"""读取本机微信数据的流水线底座：定位 wechat-cli、检查/提取密钥、列会话、取增量消息。

只读微信数据。提取密钥会调用上游 wechat-cli init（重签微信 + 读取进程内存），需要管理员密码。
"""
from __future__ import annotations

import html
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import wechat_fastdb
import wechat_media

HERE = Path(__file__).resolve().parent
PLUS = HERE / "wechat_cli_plus.py"
STATE_DIR = Path(os.path.expanduser("~/.wechat-cli"))
KEYS_FILE = STATE_DIR / "all_keys.json"
CONFIG_FILE = STATE_DIR / "config.json"
# 消息行形如 "[2026-12-01 09:00] 张三: 正文" 或 "[...] [系统] 正文"
LINE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?)\] (.*)$", re.S)
SEARCH_CHAT = re.compile(r"^\[([^\]]*)\] (.*)$", re.S)  # search 结果在时间后多一段 [会话名]
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
LOCAL_TIME = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")  # 控制台把台北的日子换成的本机时间（见 weexporter_web.upstream_time）
MSG_TYPES = ("text", "link", "file", "image", "voice", "video", "sticker", "location", "call", "system")
PAGE_SIZE = 50
SEARCH_MAX = 500  # wechat-cli search 单次最多返回 500 条
AT_RANGE = (946684800, 4102444800)  # 定位到某一秒：2000-01-01 到 2100-01-01 之间才算合理
URL = re.compile(r"https?://[^\s<>\"'，。；：！？、（）【】「」《》]+")
ARTICLE_HOST = "mp.weixin.qq.com"
OSASCRIPT = "/usr/bin/osascript"  # 弹系统密码框用；测试换成假的
SUDO = "/usr/bin/sudo"  # root 用它以当前用户身份预检、跑 tee 写日志（见 privileged_script）；测试换成直通的假的
PRIV_TMP_DIR = "/private/var/tmp"  # root 独占、带 sticky 位的临时目录；单测可改指临时目录
OSA_CANCELED = re.compile(r"(?<![\w-])-128(?!\d)")  # AppleScript 用户取消错误码 (-128)，避免误匹配路径或参数里的 -128


class PipelineError(Exception):
    """wechat-cli 调用或环境检查失败，message 面向用户。"""


def bundled() -> bool:
    """发行版（下载的 app）：Swift 起控制台时设 WEEXPORTER_APP=<.app 的路径>，wechat-cli 装在包内 Python 里。"""
    return bool(os.environ.get("WEEXPORTER_APP"))


def wechat_cli_bin(configured: str = "") -> str:
    """定位 wechat-cli：发行版就是包内 Python（见 cli_argv）；开发版配置优先，其次同级 .venv，再 PATH。"""
    if bundled():
        return sys.executable
    if configured:
        return os.path.expanduser(configured)
    venv = HERE / ".venv" / "bin" / "wechat-cli"
    if venv.is_file():
        return str(venv)
    found = shutil.which("wechat-cli")
    if found:
        return found
    return os.path.expanduser("~/.local/bin/wechat-cli")


def cli_argv(wechat_cli: str) -> list:
    """怎么调用 wechat-cli。装在虚拟环境里的 Python 版走 wechat_cli_plus（还原卡片消息）；
    npm 编译版之类没法替换内部函数，只能直接调用，卡片保持上游的简略格式。
    发行版一律 <包内 python> wechat_cli_plus.py，不用 pip 生成的 wechat-cli 入口脚本（里面写死了构建机上的路径）。"""
    if bundled():
        return [sys.executable, str(PLUS)]
    exe = Path(wechat_cli)
    python = exe.with_name("python")
    if PLUS.is_file() and python.is_file() and (exe.parent.parent / "pyvenv.cfg").is_file():
        return [str(python), str(PLUS)]
    return [wechat_cli]


WECHAT_RUNNING_TTL = 3.0
_STATUS_LOCK = threading.Lock()
_running_cache: tuple[int, float, bool] | None = None
_voice_cache: dict[str, tuple] = {}


def invalidate_status_cache() -> None:
    """清掉进程在跑与语音库的短缓存（设置向导做完一步、或测试主动刷新时用）。"""
    global _running_cache
    with _STATUS_LOCK:
        _running_cache = None
        _voice_cache.clear()


def can_run_inprocess(wechat_cli: str) -> bool:
    """当前进程自己就是跑 wechat_cli_plus 的那个 Python，且上游 wechat_cli.core 可导入时，直接进程内查库。
    任何测试替身脚本（stub-wechat-cli、自定义 STUB、假 .venv 脚本）都不满足 samefile(sys.executable)，100% 走原样 subprocess。"""
    if os.environ.get("WECHAT_CLI_SUBPROCESS"):
        return False
    try:
        if bundled():
            ok = wechat_cli == sys.executable
        else:
            argv = cli_argv(wechat_cli)
            ok = len(argv) == 2 and os.path.exists(argv[0]) and os.path.samefile(argv[0], sys.executable)
    except OSError:
        return False
    return ok and wechat_fastdb.load_upstream_core() is not None


def wechat_running() -> bool:
    global _running_cache
    now = time.monotonic()
    run_id = id(subprocess.run)
    with _STATUS_LOCK:
        if _running_cache is not None and _running_cache[0] == run_id and now < _running_cache[1]:
            return _running_cache[2]
    try:
        alive = subprocess.run(["/usr/bin/pgrep", "-x", "WeChat"],
                               capture_output=True).returncode == 0
    except OSError:
        alive = False
    with _STATUS_LOCK:
        _running_cache = (run_id, now + WECHAT_RUNNING_TTL, alive)
    return alive


def keys_present() -> bool:
    return KEYS_FILE.is_file() and CONFIG_FILE.is_file()


def setup_status(wechat_cli: str) -> dict:
    """UI 初始化页用：installed / no_keys / wechat_not_running / ready。"""
    if not Path(wechat_cli).is_file():
        return {"state": "not_installed", "wechat_running": wechat_running(), "wechat_cli": wechat_cli, "cards": False}
    running = wechat_running()
    cards = len(cli_argv(wechat_cli)) > 1
    if not keys_present():
        return {"state": "wechat_not_running" if not running else "no_keys",
                "wechat_running": running, "wechat_cli": wechat_cli, "cards": cards}
    return {"state": "ready", "wechat_running": running, "wechat_cli": wechat_cli, "cards": cards,
            "images": cards and wechat_media.load_key() is not None, "voice": cards and voice_ready(wechat_cli)}


def voice_ready(wechat_cli: str) -> bool:
    """语音解码库 silk-python 装了没有（不起进程）：发行版看包内 Python 找不找得到 pysilk，开发版看 wechat-cli 的虚拟环境目录。"""
    if bundled():
        with _STATUS_LOCK:
            cached = _voice_cache.get("__bundled__")
            if cached is not None:
                return cached[0]
        ready = importlib.util.find_spec("pysilk") is not None
        with _STATUS_LOCK:
            _voice_cache["__bundled__"] = (ready,)
        return ready

    venv = Path(wechat_cli).parent.parent
    with _STATUS_LOCK:
        cached = _voice_cache.get(wechat_cli)
    if cached is not None:
        sp_dir, sp_mt, ready = cached
        if sp_dir is not None:
            try:
                if os.stat(sp_dir).st_mtime_ns == sp_mt:
                    return ready
            except OSError:
                pass
        elif not (venv / "lib").exists():
            return False

    sp_dirs = list(venv.glob("lib/python3*/site-packages"))
    if sp_dirs:
        sp = sp_dirs[0]
        try:
            sp_mt = os.stat(sp).st_mtime_ns
        except OSError:
            sp_mt = -1
        ready = any((d / "pysilk").exists() for d in sp_dirs)
        entry = (sp if len(sp_dirs) == 1 else None, sp_mt, ready)
        if entry[0] is not None:
            with _STATUS_LOCK:
                _voice_cache[wechat_cli] = entry
        return ready

    with _STATUS_LOCK:
        _voice_cache[wechat_cli] = (None, 0, False)
    return False


def voice_wav(wechat_cli: str, server_id: str, timeout: int = 120) -> bytes:
    """一条语音转好的 WAV（见 wechat_cli_plus.voice）。"""
    argv = cli_argv(wechat_cli)
    if len(argv) == 1 or not wechat_media.VOICE_ID.fullmatch(server_id or ""):
        raise wechat_media.MediaError("语音取不到")
    if can_run_inprocess(wechat_cli):
        return wechat_fastdb.get_reader().voice_wav(server_id)
    try:
        proc = subprocess.run([*argv, "voice", server_id], capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise wechat_media.MediaError("语音转换超时")
    if proc.returncode == 4:
        raise wechat_media.MediaError("没装语音解码库，在项目目录运行 ./install.sh")
    if proc.returncode != 0 or not proc.stdout.startswith(b"RIFF"):
        raise wechat_media.MediaError("这条语音本机没有或转不出来")
    return proc.stdout


def wechat_db(wechat_cli: str, rel_key: str) -> str | None:
    """某个微信库（相对 db_storage，如 contact/contact.db、head_image/head_image.db）解开后的本机路径；
    不在进程内查库的环境（测试替身、没装上游）或取不到是 None。"""
    if can_run_inprocess(wechat_cli):
        return wechat_fastdb.get_reader().db_path(rel_key)
    return None


def self_username(wechat_cli: str) -> str:
    """本机登录的微信号；不在进程内查库的环境或认不出是空串。"""
    if can_run_inprocess(wechat_cli):
        return wechat_fastdb.get_reader().self_username()
    return ""


def init_argv(wechat_cli: str) -> list:
    """提取数据库密钥的命令：发行版 <包内 python> -I -m wechat_cli.main init --force，开发版 <wechat-cli> init --force。

    -I：这条以 root 跑，别让 PYTHONPATH（任何用户进程都能用 launchctl setenv 设）和当前目录混进来；site-packages 照旧在，
    -m 照样找得到 wechat_cli。"""
    if bundled():
        return [sys.executable, "-I", "-m", "wechat_cli.main", "init", "--force"]
    return [wechat_cli, "init", "--force"]


def init_command(wechat_cli: str) -> str:
    """构造一条 shell：以 root 跑 init_argv，核对无符号链接与跨用户硬链接后再把 ~/.wechat-cli 交还当前用户。单独函数便于单测。"""
    user = _shell_quote(_current_user())
    state = _shell_quote(str(STATE_DIR))
    uid = int(os.getuid())
    return (f"{shlex.join(init_argv(wechat_cli))} && "
            f"[ -d {state} ] && [ ! -L {state} ] && "
            f"[ -z \"$(/usr/bin/find -P {state} ! -type d -links +1 ! -uid {uid} -print -quit)\" ] && "
            f"/usr/sbin/chown -RP {user} {state} && /bin/chmod -h 700 {state} && /bin/chmod -h 600 {state}/*.json")


def privileged_script(command: str, log: Path, prompt: str) -> str:
    """给 osascript -e 的 AppleScript：弹系统密码框（写明 prompt），以 root 跑 command，结果是「exit=<command 的退出码>」。

    osascript … with administrator privileges 只设 euid=0、留 ruid 为调用者（Apple TN2065），会导致 /usr/bin/sudo 认成非 root
    在无 TTY 下索要密码退出 1；故先经 Python -I 在 euid==0 时调 os.setuid(0) 把 ruid 一并升为 0，再 exec /bin/sh -c 跑内层脚本。
    root 自己不碰 log 这个路径（log 在用户主目录下，密码框开着时可能被换成符号链接，root 打开它就会把输出写到别处），
    日志一律由以当前用户身份跑的 tee 打开。步骤：
      1. 先用 tee 预检一次（读 /dev/null、不写内容）——日志建不了/打不开就在跑 command 之前退出、给 exit=1；
      2. command 的输出先进 root 在 /private/var/tmp 下 mktemp 出来的临时文件（root 独占粘滞目录，不受调用方 TMPDIR 影响），退出码当场存进 c；
      3. 之后才 tee 把临时文件追加进日志（-a 接在调用方先写的开头后面）。
    这样 tee 这一步再失败，command 的真实退出码也照样经 fd 3 到 stdout——全程没有管道，不会被 SIGPIPE 打断，
    也不会被 tee/sudo 的退出状态盖掉。command 拿不到 fd 3（3>&-），它自己输出的「exit=」只进临时文件/日志，冒充不了。
    command 由调用方拼好（路径用 _shell_quote），这里不拼用户输入。POSIX sh（/bin/sh 不一定是 bash，没有 PIPESTATUS）。
    整段 shell 永远以 0 退出（最后一句是 echo）：osascript 的 do shell script 只在 shell 退 0 时才把 stdout 当结果带回来，
    退出码一律靠 stdout 上的「exit=N」传，不靠 shell 的退出状态。预检/建临时文件失败就给 exit=1，且在此之前 command 不跑。
    """
    tee = f"{_shell_quote(SUDO)} -u '#{os.getuid()}' /usr/bin/tee -a {_shell_quote(str(log))}"
    mktemp_tpl = _shell_quote(PRIV_TMP_DIR.rstrip("/") + "/weexporter.XXXXXXXXXX")
    inner = (
        "exec 3>&1; "
        f"if {tee} </dev/null >/dev/null 2>&1; then "
        f"if t=$(/usr/bin/mktemp {mktemp_tpl}) && [ -n \"$t\" ]; then "
        f"( {command} ) >\"$t\" 2>&1 3>&-; c=$?; "
        f"{tee} >/dev/null <\"$t\"; /bin/rm -f \"$t\"; echo exit=$c >&3; "
        "else echo exit=1 >&3; fi; "
        "else echo exit=1 >&3; fi"
    )
    boot = 'import os, sys; os.geteuid() == 0 and os.setuid(0); os.execv("/bin/sh", ["/bin/sh", "-c", sys.argv[1]])'
    shell = f"exec {_shell_quote(sys.executable)} -I -c {_shell_quote(boot)} {_shell_quote(inner)}"
    return f"do shell script {_osa_quote(shell)} with administrator privileges with prompt {_osa_quote(prompt)}"


def run_privileged(command: str, log: Path, prompt: str, timeout: int = 600) -> int:
    """弹系统密码框以 root 跑 command（见 privileged_script），返回它的退出码。密码由系统对话框收集，本进程看不到。"""
    try:
        proc = subprocess.run([OSASCRIPT, "-e", privileged_script(command, log, prompt)],
                              capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise PipelineError("超时")
    except OSError as e:
        raise PipelineError("没能弹出系统密码框：%s" % e)
    if OSA_CANCELED.search(proc.stderr):  # 用户在密码框点了取消
        raise PipelineError("已取消")
    code = re.fullmatch(r"exit=(\d+)", proc.stdout.strip())  # stdout 只该有这一行（见 privileged_script）
    if not code:
        last = proc.stderr.strip().splitlines()
        raise PipelineError("没能弹出系统密码框：" + (last[-1][:200] if last else "osascript 退出码 %d" % proc.returncode))
    return int(code.group(1))


def run_init_privileged(wechat_cli: str, log: Path | None = None, timeout: int = 180) -> int:
    """弹系统密码框提取数据库密钥（init_command），返回提取到的密钥个数（KEYS_FILE 的条目数，读不到算 0）。

    输出写进 log；log 为 None 时写进临时文件、跑完删掉。init 退出码非 0 抛 PipelineError，带退出码和日志最后一行
    （认是什么错归 wechat_diagnose）——不然上次留下的 KEYS_FILE 会被当成这次提到的。
    """
    if not Path(wechat_cli).is_file():
        raise PipelineError("还没有安装 wechat-cli，请先运行 ./install.sh")
    if not wechat_running():
        raise PipelineError("请先打开并登录微信，再提取密钥")
    temp = log is None
    if temp:
        fd, name = tempfile.mkstemp(suffix=".log")
        os.close(fd)
        log = Path(name)
    try:
        code = run_privileged(init_command(wechat_cli), log, "微信监控转发要提取微信数据库密钥", timeout)
        if code != 0:
            try:
                last = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            except OSError:
                last = []
            raise PipelineError("提取密钥失败（退出码 %d）%s" % (code, "：" + last[-1][:200] if last else ""))
    finally:
        if temp:
            log.unlink(missing_ok=True)
    try:
        keys = json.loads(KEYS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    return len(keys) if isinstance(keys, dict) else 0


def obtain_image_key(timeout: int = 300) -> dict:
    """获取图片密钥：先试推导；不行就弹管理员密码框，以 root 扫描微信内存。"""
    msg = wechat_media.msg_dir()
    if not msg:
        raise PipelineError("请先提取数据库密钥")

    def scan(pid, blocks):
        cmd = " ".join(_shell_quote(x) for x in (sys.executable, "-I", str(HERE / "wechat_media.py"), "scan",
                                                  str(pid), *(b.hex() for b in blocks)))
        script = ('do shell script ' + _osa_quote(cmd) +
                  ' with administrator privileges with prompt "wechat-cli 需要从微信内存读取图片密钥"')
        try:
            result = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True,
                                    timeout=timeout)
        except subprocess.TimeoutExpired:
            raise PipelineError("扫描微信内存超时，请重试")
        if OSA_CANCELED.search(result.stderr):
            raise PipelineError("已取消")
        if "task_for_pid" in result.stderr:
            raise PipelineError("没有权限读取微信内存：微信可能更新过，需要重新签名。点「重新提取密钥」，"
                                "完全退出并重新登录微信后再试")
        return result.stdout.strip().encode() or None

    try:
        return {"source": wechat_media.obtain_key(msg, scan)}
    except wechat_media.MediaError as e:
        raise PipelineError(str(e))


def run_cli(wechat_cli: str, *args: str, timeout: int = 60, env: dict | None = None) -> dict:
    """跑一条 wechat-cli 子命令，解析 JSON；失败抛 PipelineError（含最后一行原因）。"""
    if not (env and env.get("WECHAT_CLI_SUBPROCESS")) and can_run_inprocess(wechat_cli):
        got = wechat_fastdb.get_reader().run_cli(args, env=env)
        if got is not None:
            return got
    try:
        proc = subprocess.run([*cli_argv(wechat_cli), *args, "--format", "json"],
                              capture_output=True, text=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise PipelineError("wechat-cli 响应超时")
    except OSError as e:
        raise PipelineError("无法运行 wechat-cli：%s" % type(e).__name__)
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        last = (proc.stderr or proc.stdout or "").strip().splitlines()
        hint = last[-1][:200] if last else "没有输出"
        if "PermissionError" in (proc.stderr or ""):
            hint = "无法读取微信数据，请确认已授予磁盘访问权限并完成初始化"
        raise PipelineError("读取微信数据失败：" + hint)
    return data


def list_sessions(wechat_cli: str, limit: int = 50) -> list:
    data = run_cli(wechat_cli, "sessions", "--limit", str(limit))
    rows = data if isinstance(data, list) else data.get("sessions", [])
    return [r for r in rows if isinstance(r, dict) and r.get("username")]


def parse_line(line: str) -> dict:
    """把一条消息字符串拆成 {time, sender, text, raw}。"""
    if not isinstance(line, str):
        return {"time": "", "sender": "", "text": str(line), "raw": str(line)}
    m = LINE.match(line)
    if not m:
        return {"time": "", "sender": "", "text": line, "raw": line}
    stamp, rest = m.group(1), m.group(2)
    if rest.startswith("[系统] "):
        sender, text = "[系统]", rest[len("[系统] "):]
    elif ": " in rest:
        sender, text = rest.split(": ", 1)
    else:
        sender, text = "", rest
    return {"time": stamp, "sender": sender, "text": text, "raw": line}


def parse_search_line(line: str) -> dict:
    """search 结果形如 "[时间] [会话] 发送者: 正文"，比 history 多一个 chat 字段。"""
    m = LINE.match(line) if isinstance(line, str) else None
    if not m:
        return {**parse_line(line), "chat": ""}
    stamp, rest = m.groups()
    chat = ""
    c = SEARCH_CHAT.match(rest)
    if c and c.group(1) != "系统":
        chat, rest = c.groups()
    return {**parse_line("[%s] %s" % (stamp, rest)), "chat": chat, "raw": line}


def query_args(start: str = "", end: str = "", msg_type: str = "", at=None) -> list:
    """查询条件 → wechat-cli 参数，逐项校验。start / end 是本机的日期（结束日期由 wechat-cli 按整天计入）或本机时间
    「YYYY-MM-DD HH:MM:SS」（控制台按台北的日子换好的）；at（Unix 秒）取到这一秒为止（本机时间，带时分秒），给了就盖过 end。"""
    args = []
    if at is not None:
        if type(at) is not int or not AT_RANGE[0] <= at <= AT_RANGE[1]:
            raise ValueError("定位的时间不正确。")
        end = ""
    for value, flag in ((start, "--start-time"), (end, "--end-time")):
        if value:
            if not isinstance(value, str) or not (DATE.fullmatch(value) or LOCAL_TIME.fullmatch(value)):
                raise ValueError("日期格式应为 YYYY-MM-DD")
            args += [flag, value]
    if at is not None:
        args += ["--end-time", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(at))]
    if msg_type:
        if msg_type not in MSG_TYPES:
            raise ValueError("消息类型无效")
        args += ["--type", msg_type]
    return args


NO_RECORDS = re.compile(r"找不到 (.+) 的消息记录$")  # wechat-cli 的原话


def query_messages(wechat_cli: str, chat: str = "", keyword: str = "", start: str = "", end: str = "",
                   msg_type: str = "", offset: int = 0, limit: int = PAGE_SIZE, timeout: int = 60,
                   media: bool = False, records: bool = False, at=None):
    """查历史，返回 (标题, 消息列表)。消息按时间正序；offset 从最新一条往前数。

    没有关键词时按会话翻页（history）；有关键词时走 search，chat 为空表示全部会话。
    media=True 时图片、视频消息末尾带 ⟦img:…⟧ 标记（见 wechat_cli_plus.install_media），只给控制台显示用。
    records=True 时每条是结构化记录（见 wechat_cli_plus.build_record、wechat_records），不再拆成字符串。
    at 是 Unix 秒：只取到这一秒为止的（见 query_args）。
    """
    if keyword:
        args = ["search", keyword, "--limit", str(min(limit, SEARCH_MAX))] + (["--chat", chat] if chat else [])
    elif chat:
        args = ["history", chat, "--limit", str(limit)]
    else:
        raise ValueError("请先选择会话。")
    try:
        extra = {"WECHAT_PLUS_JSON": "1"} if records else {"WECHAT_PLUS_MEDIA": "1"} if media else None
        out = run_cli(wechat_cli, *args, "--offset", str(offset), *query_args(start, end, msg_type, at), timeout=timeout,
                      env={**os.environ, **extra} if extra else None)
    except PipelineError as e:
        # 会话列表里有、本机却一条消息都没存的（多是很久没动静的公众号）：当成空的，不算出错
        empty = NO_RECORDS.search(str(e))
        if not empty:
            raise
        return empty.group(1), []
    rows = out.get("results" if keyword else "messages") or []
    title = (out.get("scope") or chat or "全部会话") if keyword else (out.get("chat") or chat)
    if records:
        return title, [r for r in rows if isinstance(r, dict)]
    return title, [parse_search_line(x) if keyword else parse_line(x) for x in rows]


def article_links(text: str) -> list:
    """从一段正文里抽取规范化的公众号文章链接（去重、保序）。"""
    out = {}
    for raw in URL.findall(text or ""):
        url = html.unescape(raw)
        if "..." in url or "…" in url:  # 截断链接，先于 rstrip 判断
            continue
        url = url.rstrip(".,;:!?)]}'\"")
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]
        norm = _public_article_url(url)
        if norm:
            out[norm] = None
    return list(out)


def _public_article_url(value: str) -> str:
    # 与 wechat_cli.public_article_url 同口径，避免跨模块导入环
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    if not isinstance(value, str) or len(value) > 2048 or re.search(r"[\s\x00-\x1f\x7f]", value):
        return ""
    try:
        parts = urlsplit(value)
        query = dict(parse_qsl(parts.query, max_num_fields=32))
    except ValueError:
        return ""
    if parts.scheme != "https" or parts.netloc.lower() != ARTICLE_HOST:
        return ""
    if re.fullmatch(r"/s/[A-Za-z0-9_-]+", parts.path):
        return urlunsplit(("https", ARTICLE_HOST, parts.path, "", ""))
    if parts.path != "/s" or not query.get("__biz") or not re.fullmatch(r"\d+", query.get("mid", "")):
        return ""
    keys = ("__biz", "mid", "idx", "sn", "chksm")
    fields = [(k, query[k]) for k in keys if k in query and query[k]]
    return urlunsplit(("https", ARTICLE_HOST, "/s", urlencode(fields, safe="="), ""))


def _current_user() -> str:
    return os.environ.get("SUDO_USER") or os.environ.get("USER") or str(os.getuid())


def _shell_quote(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _osa_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
