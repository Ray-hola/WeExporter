"""微信这个 app 本身：已装版本、签名、腾讯官网的最新版、下载和校验安装包、进程和账号目录、退出和打开。

设置向导（wechat_setup）调这里。只查、只下载、只读挂载；真正改 /Applications 的事在 wechat_privileged。
标准库。起子进程的函数都带 run=subprocess.run，联网的带 fetch，测试注入假的。

fetch(url, method="GET", timeout=20) 的约定：返回能 `with` 的响应，有 .headers（.get("Content-Length")）和 .read(n)
（读到空字节串为止）。默认的 _open 就是 urllib 的响应，只连腾讯官网和下载站，跳转也不出这两个主机。
"""
from __future__ import annotations

import http.client
from pathlib import Path
import plistlib
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from xml.parsers.expat import ExpatError

APP = Path("/Applications/WeChat.app")
BUNDLE_ID = "com.tencent.xinWeChat"
TEAM_ID = "5A4RE8SF68"  # 腾讯；本机没被重签、仍是腾讯签名的 Frameworks/wechat.dylib 上读到的就是它
OFFICIAL_PAGE = "https://mac.weixin.qq.com/"
DMG_LINK = re.compile(r"https://dldir1v6\.qq\.com/weixin/Universal/Mac/WeChatMac_(\d+(?:\.\d+)+)\.dmg")
PANES = {
    "disk": "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
    "appmgmt": "x-apple.systempreferences:com.apple.preference.security?Privacy_AppBundles",
}
HOSTS = ("mac.weixin.qq.com", "dldir1v6.qq.com")  # 默认 fetch 只连这两个（含跳转）
PAGE_MAX = 2 << 20  # 官网页最多读 2 MB
CHUNK = 1 << 20  # 下载一块 1 MB：500 MB 的包约 500 次 progress
ETIME = re.compile(r"(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)")  # ps 的 etime：[[dd-]hh:]mm:ss


class PackageError(Exception):
    """下载或安装包校验没过。check 是哪一项（download、size、mount、bundle、version、signature、team、notarized），
    消息是给人看的中文：哪一项没过、旧微信没动。"""

    def __init__(self, check: str, message: str = ""):
        super().__init__(message or f"安装包检查没过（{check}）。现有的微信没动。")
        self.check = check


def files_dir() -> Path:
    """微信的数据目录。每次按当时的家目录算（测试会改 HOME）。"""
    return Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"


def _sh(run, argv: list, timeout: float = 60) -> subprocess.CompletedProcess:
    """跑一条命令。起不来、超时都当成失败的结果（returncode -1），不往外抛。"""
    try:
        return run(argv, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(argv, -1, "", f"{type(e).__name__}: {e}")


def _why(r) -> str:
    """命令输出最后一行，给错误消息带上：「（xxx）」；没有输出就是空。"""
    lines = [x.strip() for x in (r.stderr or r.stdout or "").splitlines() if x.strip()]
    return f"（{lines[-1][:160]}）" if lines else ""


# —— 已装的微信 ——
def installed(app: Path = APP) -> dict | None:
    """读 Contents/Info.plist：{"version", "bundle_id"}。没装、plist 读不出来、没有版本号都是 None。"""
    try:
        info = plistlib.loads((Path(app) / "Contents" / "Info.plist").read_bytes())
    except (OSError, ValueError, ExpatError):
        return None
    version = info.get("CFBundleShortVersionString") if isinstance(info, dict) else None
    if not isinstance(version, str) or not version:
        return None
    bundle_id = info.get("CFBundleIdentifier")
    return {"version": version, "bundle_id": bundle_id if isinstance(bundle_id, str) else ""}


def _identity(app: Path, run) -> tuple:
    """(Team ID 或 None, 是不是 ad-hoc)。codesign -dv 的结果写在 stderr；没签的、没装的都是 (None, False)。"""
    r = _sh(run, ["/usr/bin/codesign", "-dv", str(app)])
    text = (r.stderr or "") + (r.stdout or "")
    m = re.search(r"^TeamIdentifier=(.+)$", text, re.M)
    team = m.group(1).strip() if m else None
    return (None if team in (None, "not set") else team), bool(re.search(r"^Signature=adhoc\b", text, re.M))


def signature(app: Path = APP, run=subprocess.run) -> dict:
    """{"team": Team ID 或 None, "adhoc": 是不是 ad-hoc 签名, "task_allow": entitlements 里有没有 get-task-allow（为 true）}。
    重签过的微信是 ad-hoc、带 get-task-allow；腾讯原版是 Team ID 5A4RE8SF68。"""
    team, adhoc = _identity(app, run)
    r = _sh(run, ["/usr/bin/codesign", "-d", "--entitlements", "-", "--xml", str(app)])
    task_allow = bool(re.search(r"<key>com\.apple\.security\.get-task-allow</key>\s*<true\s*/>", r.stdout or ""))
    return {"team": team, "adhoc": adhoc, "task_allow": task_allow}


def _parts(version: str) -> list:
    return [int(m.group()) if (m := re.match(r"\d+", p)) else 0 for p in version.split(".")]


def older(installed: str, latest: str) -> bool:
    """installed 比 latest 旧吗？逐段按数字比（4.9 < 4.10），短的补 0（4.2 == 4.2.0）。
    装了比官网新的（测试版）不算旧。"""
    a, b = _parts(installed), _parts(latest)
    n = max(len(a), len(b))
    return a + [0] * (n - len(a)) < b + [0] * (n - len(b))


# —— 联网：官网版本、下载 ——
def _allowed(url: str) -> bool:
    u = urllib.parse.urlparse(url)
    return u.scheme == "https" and u.hostname in HOSTS


class _Redirects(urllib.request.HTTPRedirectHandler):
    """跳转只跟到腾讯这两个主机，别的一律拒绝（不让下载被带到别处去）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not _allowed(newurl):
            fp.close()
            raise urllib.error.URLError(f"被跳转到别的地址，已拒绝：{newurl[:100]}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, method: str = "GET", timeout: float = 20):
    """默认的 fetch：urllib 打开 url，只连 HOSTS 里的主机（https），跳转也一样。"""
    if not _allowed(url):
        raise OSError(f"只连腾讯官网和下载站，不连 {url[:100]}")
    req = urllib.request.Request(url, method=method, headers={"User-Agent": "WeExporter"})
    return urllib.request.build_opener(_Redirects).open(req, timeout=timeout)


def official_latest(fetch=_open) -> dict | None:
    """腾讯官网现在的微信版本：{"version", "url", "size"}。取官网页（20 秒）、找第一个下载链接、对它发 HEAD 取大小，
    不下载。任何一步失败（网络、改版找不到链接、没有 Content-Length）都是 None。"""
    try:
        with fetch(OFFICIAL_PAGE, method="GET", timeout=20) as r:
            page = r.read(PAGE_MAX).decode("utf-8", "replace")
        m = DMG_LINK.search(page)
        if not m:
            return None
        with fetch(m.group(0), method="HEAD", timeout=20) as r:
            size = int(r.headers.get("Content-Length") or 0)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    return {"version": m.group(1), "url": m.group(0), "size": size} if size > 0 else None


def download(url: str, dest: Path, size: int, progress, fetch=_open) -> Path:
    """把 url 下载到 dest：先写 dest.part，每块（最多 1 MB，每块 60 秒超时）调 progress(已下, size)。
    网断了、磁盘满、服务器掐断 → 删掉 .part，抛 PackageError("download")；下完大小和 size 不一样 → 删掉，抛 "size"；
    都对了才改名成 dest。progress 自己抛异常（比如取消）也删掉 .part，原样往外抛。"""
    dest = Path(dest)
    part = dest.with_name(dest.name + ".part")
    try:
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            got = 0
            with fetch(url, method="GET", timeout=60) as r, open(part, "wb") as f:
                while got <= size and (chunk := r.read(CHUNK)):  # 多过 size 就别再收了，免得塞满磁盘
                    f.write(chunk)
                    got += len(chunk)
                    progress(got, size)
            if got != size:
                raise PackageError("size", f"下载下来的文件大小对不上（收到 {got:,} 字节，服务器说是 {size:,} 字节），已删掉。现有的微信没动。")
            part.replace(dest)
        except (OSError, http.client.HTTPException) as e:
            raise PackageError("download", f"下载失败（{str(e) or type(e).__name__}），下载到一半的文件已删掉。现有的微信没动。") from e
    except BaseException:
        try:
            part.unlink(missing_ok=True)
        except OSError:  # 删不掉别盖住真正的错误
            pass
        raise
    return dest


# —— 安装包校验 ——
def detach(mount: Path, run=subprocess.run) -> None:
    """卸载安装包。卸不掉（有东西占着）就强制一次，还不行就算了，不抛。"""
    if _sh(run, ["/usr/bin/hdiutil", "detach", str(mount)]).returncode != 0:
        _sh(run, ["/usr/bin/hdiutil", "detach", "-force", str(mount)])


def _attach(dmg: Path, run) -> Path:
    """只读挂载，回挂载点。挂不上都是 PackageError("mount")；挂上了却没有挂载点的，按设备卸掉。"""
    r = _sh(run, ["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-plist", str(dmg)], timeout=600)
    if r.returncode != 0:
        raise PackageError("mount", f"安装包挂载不上{_why(r)}。现有的微信没动。")
    try:
        entities = plistlib.loads((r.stdout or "").encode("utf-8"))["system-entities"]
        mounts = [e["mount-point"] for e in entities if "mount-point" in e]
        devices = [e["dev-entry"] for e in entities if "dev-entry" in e]
    except (ValueError, ExpatError, KeyError, TypeError):
        mounts, devices = [], []
    if not mounts:
        if devices:
            detach(Path(devices[0]), run)
        raise PackageError("mount", "安装包挂载上了，但找不到挂载点。现有的微信没动。")
    return Path(mounts[0])


def _check_app(app: Path, version: str, run) -> None:
    """一项一项查，第一个没过的就抛。顺序是从便宜到贵：标识、版本、签名完整、开发者、公证。"""
    info = installed(app)
    if info is None:
        raise PackageError("bundle", "安装包里没有读得出的 WeChat.app。现有的微信没动。")
    if info["bundle_id"] != BUNDLE_ID:
        raise PackageError("bundle", f"安装包里的 App 不是微信（标识是 {info['bundle_id'] or '空'}，应为 {BUNDLE_ID}）。现有的微信没动。")
    if older(info["version"], version) or older(version, info["version"]):
        raise PackageError("version", f"安装包里的微信是 {info['version']} 版，和官网链接的 {version} 版对不上。现有的微信没动。")
    r = _sh(run, ["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], timeout=300)
    if r.returncode != 0:
        raise PackageError("signature", f"安装包里微信的代码签名校验没过{_why(r)}。现有的微信没动。")
    team, _ = _identity(app, run)
    if team != TEAM_ID:
        raise PackageError("team", f"安装包里的微信不是腾讯签名的（Team ID：{team or '无'}，应为 {TEAM_ID}）。现有的微信没动。")
    r = _sh(run, ["/usr/sbin/spctl", "--assess", "--type", "execute", str(app)], timeout=300)
    if r.returncode != 0:
        raise PackageError("notarized", f"macOS 不认安装包里的微信是公证过的{_why(r)}。现有的微信没动。")


def verify_package(dmg: Path, version: str, run=subprocess.run) -> Path:
    """只读挂载 dmg，逐项查里面的 WeChat.app（见 _check_app）。任何一项没过，先卸载再抛对应 check 的 PackageError；
    都过了返回挂载点（调用方用完自己 detach）。"""
    mount = _attach(dmg, run)
    try:
        _check_app(mount / "WeChat.app", version, run)
    except Exception:
        detach(mount, run)
        raise
    return mount


# —— 进程和账号目录 ——
def running_pid(run=subprocess.run) -> int | None:
    """微信主进程的 pid；没在跑是 None。"""
    r = _sh(run, ["/usr/bin/pgrep", "-x", "WeChat"])
    pids = (r.stdout or "").split() if r.returncode == 0 else []
    return int(pids[0]) if pids and pids[0].isdigit() else None


def started_at(pid: int, run=subprocess.run, now=time.time) -> float:
    """进程是什么时候起的（Unix 秒）：现在减去 ps 报的已运行时间。进程没了、输出认不出来，就当刚起（写入检查自然不过）。"""
    r = _sh(run, ["/bin/ps", "-o", "etime=", "-p", str(pid)])
    t = now()
    m = ETIME.fullmatch((r.stdout or "").strip()) if r.returncode == 0 else None
    if not m:
        return t
    days, hours, minutes, seconds = (int(x or 0) for x in m.groups())
    return t - (days * 86400 + hours * 3600 + minutes * 60 + seconds)


def _newest(account: Path) -> float:
    """账号文件夹里 db_storage/*/* 最新的修改时间；一个都没有是 0。"""
    try:
        paths = list((account / "db_storage").glob("*/*"))
    except OSError:
        return 0.0
    newest = 0.0
    for p in paths:
        try:
            newest = max(newest, p.stat().st_mtime)
        except OSError:  # 写到一半被换掉了
            pass
    return newest


def current_account() -> Path | None:
    """这次登录的账号文件夹：数据目录下有 db_storage 的文件夹里，最近有写入的那个（登录过两个账号时不挑到旧的）。
    没有、目录读不了（没开完全磁盘访问）都是 None。"""
    try:
        accounts = [p for p in files_dir().iterdir() if (p / "db_storage").is_dir()]
    except OSError:
        return None
    return max(accounts, key=lambda a: (_newest(a), a.name), default=None)


def written_since(account: Path | None, ts: float) -> bool:
    """这个账号的数据库在 ts（Unix 秒）之后写过吗？没有账号是 False。"""
    return account is not None and _newest(account) >= ts


# —— 打开和退出 ——
def _launch(run, argv: list, what: str) -> None:
    r = _sh(run, argv)
    if r.returncode != 0:
        raise OSError(f"{what}失败{_why(r)}")


def open_wechat(run=subprocess.run) -> None:
    """打开微信。打不开（没装）抛 OSError。"""
    _launch(run, ["/usr/bin/open", "-b", BUNDLE_ID], "打开微信")


def open_pane(which: str, run=subprocess.run) -> None:
    """打开系统设置里 PANES[which] 那一页。"""
    _launch(run, ["/usr/bin/open", PANES[which]], "打开系统设置")


def quit_wechat(run=subprocess.run, wait: float = 10) -> bool:
    """让微信自己退出，每 0.5 秒看一次进程，wait 秒内退了回 True（只在没有 app 桥时用）。
    本来就没在跑直接 True，不发退出：对没开的 app 说 quit，AppleScript 反而会先把它启动。"""
    if running_pid(run) is None:
        return True
    deadline = time.monotonic() + wait
    _sh(run, ["/usr/bin/osascript", "-e", f'tell application id "{BUNDLE_ID}" to quit'], timeout=wait)
    while running_pid(run) is not None:
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)
    return True
