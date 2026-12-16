"""全局设置：刷新间隔、保留多久、存放位置、免打扰、提醒开关、拉取口（数据接口）。

存在 config 同级的 settings.json（权限 600），仅本机自用。读写都校验：保存时哪项不对就报哪项、不落盘；
读出来时文件里缺的、不合法的项用默认值（手改坏一项不会让监控停摆；但清理看到文件坏了就不删东西，见 broken）。
"""
from __future__ import annotations

import copy
from datetime import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
from threading import Lock

POLL_CHOICES = (10, 30, 60, 120, 300, 600, 1800)  # 刷新间隔（秒）
RETENTION_CHOICES = (7, 30, 90, 365, 0)  # 保留多久（天），0 = 一直留
DEFAULTS = {
    "poll_sec": 30, "retention_days": 30,
    "archive_dir": "~/Downloads/微信消息", "channels_dir": "~/Downloads/视频号",
    "quiet": {"on": False, "from": "23:00", "to": "08:00"},
    "badge": True, "notify_errors": True, "launch_at_login": False, "auto_download_update": True,
    "feed": {"on": False, "host": "127.0.0.1", "port": 8766},  # 拉取口：默认关，只听本机
}
TIME_RE = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
FOLDERS = {"archive_dir": "存放位置", "channels_dir": "视频号存放位置"}  # 存放位置的设置项 → 提示里的叫法
FEED_HOSTS = ("127.0.0.1", "0.0.0.0")  # 拉取口地址：本机、所有网卡，或下面的私有网段、Tailscale 网段
PRIVATE_NETS = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"))
FEED_PORTS = (1024, 65535)
PACKAGES = (".app", ".bundle", ".framework", ".plugin", ".kext", ".pkg", ".mpkg")  # 应用程序、安装包：访达里看着是一个文件，不能往里存


def _poll(v):
    if type(v) is not int or v not in POLL_CHOICES:
        raise ValueError("刷新间隔只能选 " + "、".join(map(str, POLL_CHOICES)) + " 秒")
    return v


def _retention(v):
    if type(v) is not int or v not in RETENTION_CHOICES:
        raise ValueError("保留多久只能选 " + "、".join(map(str, RETENTION_CHOICES[:-1])) + " 天，或 0（一直留）")
    return v


def _flag(label):
    def check(v):
        if type(v) is not bool:
            raise ValueError(f"{label}只能开或关")
        return v
    return check


def _folder(key):
    def check(v):
        try:
            path = Path(v).expanduser() if isinstance(v, str) else None
            ok = path is not None and path.is_absolute()
        except RuntimeError:  # ~某人/... 里的「某人」不存在，找不到他的家目录
            ok = False
        if not ok:
            raise ValueError(f"{FOLDERS[key]}要写绝对路径，或以 ~ 开头")
        if any(part.lower().endswith(PACKAGES) for part in path.parts):
            raise ValueError(f"{FOLDERS[key]}不能放在应用程序、安装包里面")
        # 清理会在存放位置下按组名找文件夹删旧文件，家目录、根目录本身太宽了
        if path.resolve() in (Path.home().resolve(), Path("/")):
            raise ValueError(f"{FOLDERS[key]}不能是家目录或根目录本身，选里面的一个文件夹")
        return v
    return check


def _quiet(v):
    if not isinstance(v, dict):
        raise ValueError("免打扰设置格式不对")
    q = {**DEFAULTS["quiet"], **v}
    if type(q["on"]) is not bool:
        raise ValueError("免打扰只能开或关")
    for k in ("from", "to"):
        if not isinstance(q[k], str) or not TIME_RE.fullmatch(q[k]):
            raise ValueError("免打扰时间要写成 HH:MM，如 23:00")
    return {"on": q["on"], "from": q["from"], "to": q["to"]}


def _feed_host(v):
    """IPv4 字面量：127.0.0.1、0.0.0.0、私有网段或 Tailscale（100.64.0.0/10）的地址。写法要规范（不收 010.0.0.1、前后空格），主机名和 IPv6 都不收。"""
    try:
        ip = ipaddress.IPv4Address(v) if isinstance(v, str) else None
    except ValueError:
        ip = None
    return ip is not None and str(ip) == v and (v in FEED_HOSTS or any(ip in net for net in PRIVATE_NETS))


def _feed(v):
    if not isinstance(v, dict):
        raise ValueError("拉取口设置格式不对")
    f = {**DEFAULTS["feed"], **v}
    if type(f["on"]) is not bool:
        raise ValueError("拉取口只能开或关")
    if not _feed_host(f["host"]):
        raise ValueError("拉取口地址只能写 127.0.0.1、0.0.0.0，或私有网段（10.x.x.x、172.16–31.x.x、192.168.x.x）、Tailscale（100.64–127.x.x）的 IPv4 地址")
    if type(f["port"]) is not int or not FEED_PORTS[0] <= f["port"] <= FEED_PORTS[1]:
        raise ValueError("拉取口端口要在 %d–%d 之间" % FEED_PORTS)
    return {"on": f["on"], "host": f["host"], "port": f["port"]}


CHECKS = {
    "poll_sec": _poll, "retention_days": _retention,
    "archive_dir": _folder("archive_dir"), "channels_dir": _folder("channels_dir"),
    "quiet": _quiet,
    "badge": _flag("菜单栏未读数"), "notify_errors": _flag("出错通知"),
    "launch_at_login": _flag("开机自动启动"), "auto_download_update": _flag("自动下载更新"),
    "feed": _feed,
}


class Settings:
    """settings.json 的读写。线程安全；按 (st_mtime_ns, st_size, st_ino) 缓存，外部手改文件 stat 一变即重读。
    save 只改传进来的项，没传的保持现在的值。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.lock = Lock()
        self._cache_lock = Lock()
        self._cache: tuple[tuple[int, int, int] | None, dict, bool] | None = None

    @staticmethod
    def _stat_key(st: os.stat_result) -> tuple[int, int, int]:
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def get(self) -> dict:
        return self.read()[0]

    def broken(self) -> bool:
        """文件在、但手改坏了：读不了、不是 JSON 对象，或者写了的项不合法（get 里这些项用的是默认值）。
        文件不在、缺几项都不算坏。清理看到坏了就不删东西：不能拿默认值去删。"""
        return self.read()[1]

    def read(self) -> tuple:
        """(设置, 坏没坏)，只读一次文件（清理用：两次读之间文件可能正被改）。缺的、不合法的项用默认值。"""
        try:
            st_before = self.path.stat()
        except FileNotFoundError:
            with self._cache_lock:
                self._cache = (None, copy.deepcopy(DEFAULTS), False)
            return copy.deepcopy(DEFAULTS), False
        except OSError:
            with self._cache_lock:
                self._cache = None
            return copy.deepcopy(DEFAULTS), True
        key = self._stat_key(st_before)
        if os.access(self.path, os.R_OK):
            with self._cache_lock:
                cached = self._cache
                if cached is not None and cached[0] == key:
                    return copy.deepcopy(cached[1]), cached[2]
        try:
            raw_text = self.path.read_text(encoding="utf-8")
            st_after = self.path.stat()
        except FileNotFoundError:
            with self._cache_lock:
                self._cache = (None, copy.deepcopy(DEFAULTS), False)
            return copy.deepcopy(DEFAULTS), False
        except OSError:
            with self._cache_lock:
                self._cache = None
            return copy.deepcopy(DEFAULTS), True
        try:
            raw = json.loads(raw_text)
        except ValueError:
            if self._stat_key(st_after) == key:
                with self._cache_lock:
                    self._cache = (key, copy.deepcopy(DEFAULTS), True)
            return copy.deepcopy(DEFAULTS), True
        bad = not isinstance(raw, dict)
        if bad:
            raw = {}
        out = {}
        for k, check in CHECKS.items():
            try:
                out[k] = check(raw[k]) if k in raw else copy.deepcopy(DEFAULTS[k])
            except ValueError:
                out[k], bad = copy.deepcopy(DEFAULTS[k]), True
        if self._stat_key(st_after) == key:
            with self._cache_lock:
                self._cache = (key, copy.deepcopy(out), bad)
        return copy.deepcopy(out), bad

    def save(self, data: dict, console_port: int | None = None) -> dict:
        """data 里给了的项盖在现在的设置上（没给的保持原样，免打扰、拉取口里没给的也一样），整体校验后才写。
        console_port 是控制台正在用的端口：拉取口的端口不能和它一样（同一个端口绑不了两次）。只在这次动了拉取口设置、
        或拉取口开着时才比：关着的拉取口别拦着存别的项。"""
        if not isinstance(data, dict):
            raise ValueError("设置格式不对")
        with self.lock:  # 读—合并—写在一把锁里，两个只改一项的保存不会互相盖掉
            current = self.get()
            merged = {**current, **data}
            if isinstance(data.get("quiet"), dict):
                merged["quiet"] = {**current["quiet"], **data["quiet"]}
            if isinstance(data.get("feed"), dict):
                merged["feed"] = {**current["feed"], **data["feed"]}
            out = {key: check(merged[key]) for key, check in CHECKS.items()}
            if console_port is not None and out["feed"]["port"] == console_port and ("feed" in data or out["feed"]["on"]):
                raise ValueError("拉取口端口不能和控制台的一样（%d），换一个" % console_port)
            for key, label in FOLDERS.items():
                try:
                    Path(out[key]).expanduser().mkdir(parents=True, exist_ok=True)
                except (OSError, ValueError, RuntimeError):
                    raise ValueError(f"{label}建不了：{out[key]}") from None
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
            try:
                st = self.path.stat()
                with self._cache_lock:
                    self._cache = (self._stat_key(st), copy.deepcopy(out), False)
            except OSError:
                with self._cache_lock:
                    self._cache = None
        return copy.deepcopy(out)

    def archive_dir(self) -> Path:
        return Path(self.get()["archive_dir"]).expanduser()

    def channels_dir(self) -> Path:
        return Path(self.get()["channels_dir"]).expanduser()

    def in_quiet(self, now: datetime) -> bool:
        """现在在不在免打扰时段里。时段可以跨午夜；没开、起止相同都算不在。"""
        q = self.get()["quiet"]
        start, end, t = q["from"], q["to"], now.strftime("%H:%M")
        if not q["on"] or start == end:
            return False
        return start <= t < end if start < end else t >= start or t < end
