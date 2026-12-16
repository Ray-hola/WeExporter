"""微信 4.x 的图片和视频：按消息找到磁盘上的文件、解密图片。只用标准库，AES 走 macOS 自带的 CommonCrypto。

文件位置（相对 <账号目录>/msg）：
  图片  attach/<会话 username 的 md5>/<年-月>/Img/<md5>.dat，另有 _h.dat（高清）、_t.dat（缩略图）
  视频  video/<年-月>/<md5>.mp4 和 <md5>_thumb.jpg，明文
文件名里的 md5 记在消息的 packed_info_data 里。按消息当月前后找不到时，再找这个会话的所有月份目录
（文件常常放在下载那个月），最后查 db_storage/hardlink/hardlink.db（微信自己记的「md5 → 目录和文件名」）。
  文件  file/<年-月>/<原文件名>
表情（自定义表情、表情包）不在本机目录里，消息 XML 带腾讯 CDN 地址（cdnurl/thumburl），
由控制台后端代取：只放行 qq.com / qpic.cn 的 http(s) 地址，跳转也不能出这两个域。
语音是 SILK，存在 db_storage/message/media_N.db 的 VoiceInfo 表（按消息 server_id 查），
解码靠 silk-python（install.sh 装进 .venv），转成 WAV 给浏览器放。

图片 .dat 是 V2 加密：15 字节头（魔数、AES 段长、异或段长），开头一段 AES-128-ECB，中间原样，
末尾一段单字节异或。AES 密钥是 16 个字母数字，不在数据库密钥里：先试从本机文件推导，推导不出再
以管理员权限扫描微信进程内存，拿加密的缩略图逐个验证候选。异或值从缩略图末尾（JPEG 以 FF D9 结尾）反推。
"""
from __future__ import annotations

import base64
from collections import Counter, OrderedDict
import ctypes
from datetime import datetime
import hashlib
import html
import io
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit
import urllib.request
import wave

STATE_DIR = Path(os.path.expanduser("~/.wechat-cli"))
CONFIG_FILE = STATE_DIR / "config.json"
KEY_FILE = STATE_DIR / "image_key.json"
V1 = b"\x07\x08V1\x08\x07"
V2 = b"\x07\x08V2\x08\x07"
V1_KEY = b"cfcd208495d565ef"
HEAD = 15
IMG = re.compile(r"attach/[0-9a-f]{32}/\d{4}-\d{2}/Img/[0-9a-f]{32}")
VIDEO = re.compile(r"video/\d{4}-\d{2}/[0-9a-f]{32}")
MONTH = re.compile(r"\d{4}-\d{2}")
# 微信 4.2 是 _v4（本机核对过）；_v3 是更早的 4.x，照 chatlog 的写法留作退路
HARDLINK_TABLES = {k: (f"{t}_hardlink_info_v4", f"{t}_hardlink_info_v3") for k, t in (("img", "image"), ("video", "video"), ("file", "file"))}
THUMB_FIRST = ("_t.dat", "_h.dat", ".dat")
FULL_FIRST = (".dat", "_h.dat", "_t.dat")
MAX_FILE = 64 * 1024 * 1024
CANDIDATE = re.compile(rb"[A-Za-z0-9]{16,}")
CHUNK = 4 * 1024 * 1024
STICKER_HOST = re.compile(r"(?:^|\.)(?:qq\.com|qpic\.cn)$")
STICKER_ATTR = re.compile(r'\b(cdnurl|thumburl)\s*=\s*"([^"]+)"')
STICKER_TOKEN = re.compile(r"[A-Za-z0-9_-]{8,4000}")
MAX_STICKER = 8 * 1024 * 1024
FILE_TOKEN = re.compile(r"(\d{4}-\d{2})/([A-Za-z0-9_-]{2,1400})")
VOICE_ID = re.compile(r"-?\d{1,20}")
SILK = b"#!SILK_V3"
VOICE_RATE = 24000


class MediaError(Exception):
    pass


def _libsystem():
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    lib.CCCrypt.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_char_p, ctypes.c_size_t,
                            ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p, ctypes.c_size_t,
                            ctypes.POINTER(ctypes.c_size_t)]
    lib.CCCrypt.restype = ctypes.c_int32
    return lib


_lib = None


def aes_ecb(key: bytes, data: bytes, encrypt: bool = False) -> bytes:
    """AES-128-ECB，不处理填充；data 长度须是 16 的倍数。"""
    global _lib
    _lib = _lib or _libsystem()
    out = ctypes.create_string_buffer(len(data))
    moved = ctypes.c_size_t()
    # kCCEncrypt=0/kCCDecrypt=1, kCCAlgorithmAES=0, kCCOptionECBMode=2
    rc = _lib.CCCrypt(0 if encrypt else 1, 0, 2, key, len(key), None, data, len(data),
                      out, len(data), ctypes.byref(moved))
    if rc != 0:
        raise MediaError("AES 运算失败")
    return out.raw[:moved.value]


def sniff(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def decrypt_dat(data: bytes, aes_key: bytes | None, xor_key: int | None) -> bytes:
    """.dat → 原始图片字节；密钥不对或格式不认识抛 MediaError。"""
    if data[:6] in (V1, V2):
        if len(data) < HEAD:
            raise MediaError("文件不完整")
        aes_size, xor_size = struct.unpack_from("<II", data, 6)
        key = V1_KEY if data[:6] == V1 else aes_key
        if not key:
            raise MediaError("还没有图片密钥")
        body = data[HEAD:]
        aes_len = aes_size - aes_size % 16 + 16  # PKCS7 总会补齐，正好整块时多一整块
        if aes_len + xor_size > len(body):
            raise MediaError("文件不完整")
        plain = aes_ecb(key, body[:aes_len])
        pad = plain[-1]
        if not 1 <= pad <= 16 or plain[-pad:] != bytes([pad]) * pad:
            raise MediaError("图片密钥不对")
        tail = body[len(body) - xor_size:] if xor_size else b""
        if tail and xor_key is None:
            raise MediaError("缺少异或值")
        return plain[:-pad] + body[aes_len:len(body) - xor_size] + tail.translate(_xor_table(xor_key))
    # 微信 3.x 的旧格式：整个文件单字节异或
    for magic in (b"\xff\xd8\xff", b"\x89PNG", b"GIF8"):
        k = data[0] ^ magic[0] if data else 0
        if len(data) > 8 and all(data[i] ^ k == magic[i] for i in range(len(magic))):
            return data.translate(_xor_table(k))
    raise MediaError("不认识的图片格式")


def _xor_table(k: int | None) -> bytes:
    return bytes(i ^ (k or 0) for i in range(256))


# ---------- 密钥与目录/缩略图缓存 ----------

_CACHE_LOCK = threading.Lock()
_key_cache: tuple[tuple[Path, int, int], tuple[bytes, int | None] | None] | None = None
_msg_dir_cache: tuple[tuple[Path, int, int], Path | None] | None = None

DIR_TTL = 2.0
_MONTH_DIRS_CACHE: dict[Path, tuple[float, int, list[str]]] = {}
_DIR_FILES_CACHE: dict[Path, tuple[float, int, frozenset[str]]] = {}

THUMB_LRU_MAX = 64
THUMB_LRU_BYTES = 16 * 1024 * 1024
_THUMB_LOCK = threading.Lock()
_THUMB_LRU: OrderedDict[tuple, tuple[bytes, str]] = OrderedDict()
_thumb_bytes = 0


def load_key() -> tuple[bytes, int | None] | None:
    global _key_cache
    kf = KEY_FILE
    try:
        st = kf.stat()
    except OSError:
        return None
    sig = (kf, st.st_mtime_ns, st.st_ino)
    with _CACHE_LOCK:
        if _key_cache is not None and _key_cache[0] == sig:
            return _key_cache[1]
    try:
        data = json.loads(kf.read_text())
        aes, xor = data["aes"].encode("ascii"), data.get("xor")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        res = None
    else:
        if len(aes) != 16 or not (xor is None or type(xor) is int and 0 <= xor <= 255):
            res = None
        else:
            res = (aes, xor)
    with _CACHE_LOCK:
        _key_cache = (sig, res)
    return res


def save_key(aes: bytes, xor: int | None) -> None:
    global _key_cache
    STATE_DIR.mkdir(mode=0o700, exist_ok=True)
    tmp = KEY_FILE.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"aes": aes.decode("ascii"), "xor": xor}, f)
    os.replace(tmp, KEY_FILE)
    with _CACHE_LOCK:
        _key_cache = None


def msg_dir(db_dir: str = "") -> Path | None:
    global _msg_dir_cache
    if not db_dir:
        cf = CONFIG_FILE
        try:
            st = cf.stat()
        except OSError:
            return None
        sig = (cf, st.st_mtime_ns, st.st_ino)
        with _CACHE_LOCK:
            if _msg_dir_cache is not None and _msg_dir_cache[0] == sig:
                return _msg_dir_cache[1]
        try:
            db_dir = json.loads(cf.read_text())["db_dir"]
        except (OSError, ValueError, KeyError, TypeError):
            with _CACHE_LOCK:
                _msg_dir_cache = (sig, None)
            return None
        res = Path(db_dir).parent / "msg"
        with _CACHE_LOCK:
            _msg_dir_cache = (sig, res)
        return res
    return Path(db_dir).parent / "msg"


def thumbnails(msg: Path, limit: int = 40) -> list:
    """最近几个月的加密缩略图，用来验证密钥、反推异或值。"""
    out = []
    for img in sorted((msg / "attach").glob("*/*/Img"), key=lambda p: p.parent.name, reverse=True):
        for f in img.glob("*_t.dat"):
            try:
                with open(f, "rb") as fh:
                    data = fh.read(MAX_FILE)
            except OSError:
                continue
            if data[:6] == V2 and len(data) >= HEAD + 16:
                out.append(data)
                if len(out) >= limit:
                    return out
    return out


def guess_xor(samples: list) -> int | None:
    """缩略图几乎都是 JPEG，末两字节是 FF D9，异或段的最后一字节就暴露了异或值。"""
    votes = Counter()
    for data in samples:
        if struct.unpack_from("<I", data, 10)[0] >= 2:
            k = data[-1] ^ 0xD9
            if data[-2] ^ k == 0xFF:
                votes[k] += 1
    return votes.most_common(1)[0][0] if votes else None


def key_works(key: bytes, blocks: list) -> bool:
    """解开每张缩略图的第一块都得到图片文件头，才算对。三张都碰巧对上的概率可以忽略。"""
    return bool(blocks) and all(sniff(aes_ecb(key, b)) for b in blocks)


def derived_keys(msg: Path) -> list:
    """mac 版 4.x 的图片密钥据说是 md5(code + wxid) 的前 16 位，code 是 kvcomm 目录里 key_<code>_*
    文件名中的数字，异或值是 code 的低 8 位。只当候选，真假由 key_works 验证。"""
    account = msg.parent.name
    wxids = {account, re.sub(r"_[0-9A-Za-z]{4}$", "", account)}
    docs = msg.parent.parent.parent
    codes = set()
    for root, dirs, files in os.walk(docs):
        depth = Path(root).relative_to(docs).parts
        dirs[:] = [] if len(depth) >= 4 else [d for d in dirs if d != "xwechat_files"]
        if depth and depth[-1] == "kvcomm":
            codes |= {int(m.group(1)) for f in files if (m := re.match(r"key_(\d+)_", f))}
    return [(hashlib.md5(f"{code}{wxid}".encode()).hexdigest()[:16].encode(), code & 0xFF)
            for code in sorted(codes) for wxid in sorted(wxids)]


def scan_memory(pid: int, blocks: list) -> bytes | None:
    """需要 root。读微信进程所有可读写内存，16 或 32 位的字母数字串取前 16 位当候选。"""
    lib = _libsystem()
    lib.task_for_pid.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.POINTER(ctypes.c_uint32)]
    lib.mach_vm_region.argtypes = [ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint64), ctypes.POINTER(ctypes.c_uint64),
                                   ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
                                   ctypes.POINTER(ctypes.c_uint32)]
    lib.mach_vm_read_overwrite.argtypes = [ctypes.c_uint32, ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint64,
                                           ctypes.POINTER(ctypes.c_uint64)]
    task = ctypes.c_uint32()
    if lib.task_for_pid(ctypes.c_uint32.in_dll(lib, "mach_task_self_").value, pid, ctypes.byref(task)) != 0:
        raise MediaError("task_for_pid 失败")
    addr, size, got = ctypes.c_uint64(), ctypes.c_uint64(), ctypes.c_uint64()
    info = (ctypes.c_int32 * 16)()
    count, port = ctypes.c_uint32(), ctypes.c_uint32()
    buf = ctypes.create_string_buffer(CHUNK)
    seen = set()
    while True:
        count.value = 9  # VM_REGION_BASIC_INFO_COUNT_64
        if lib.mach_vm_region(task, ctypes.byref(addr), ctypes.byref(size), 9, ctypes.byref(info),
                              ctypes.byref(count), ctypes.byref(port)) != 0:
            return None
        if info[0] & 3 == 3:  # VM_PROT_READ | VM_PROT_WRITE
            pos, end = addr.value, addr.value + size.value
            while pos < end:
                n = min(CHUNK, end - pos)
                if lib.mach_vm_read_overwrite(task, pos, n, ctypes.addressof(buf), ctypes.byref(got)) == 0:
                    for m in CANDIDATE.finditer(ctypes.string_at(buf, got.value)):
                        run = m.group()
                        if len(run) in (16, 32) and run[:16] not in seen:
                            seen.add(run[:16])
                            if key_works(run[:16], blocks):
                                return run[:16]
                pos += n if pos + n >= end else n - 64  # 段间重叠，免得切断跨段的串
        addr.value += size.value


def obtain_key(msg: Path, scan) -> str:
    """拿到并保存图片密钥，返回来源。scan(pid, blocks) 负责以管理员权限扫内存。"""
    samples = thumbnails(msg)
    if not samples:
        raise MediaError("没找到加密的图片缩略图，没法验证密钥")
    blocks = [d[HEAD:HEAD + 16] for d in samples[:3]]
    xor = guess_xor(samples)
    for aes, code_xor in derived_keys(msg):
        if key_works(aes, blocks):
            save_key(aes, xor if xor is not None else code_xor)
            return "推导"
    pid = wechat_pid()
    if not pid:
        raise MediaError("请先打开并登录微信")
    aes = scan(pid, blocks)
    if not aes or not key_works(aes, blocks):
        raise MediaError("没在微信内存里找到图片密钥。先在微信里点开两三张图片看大图，再试一次")
    save_key(aes, xor)
    return "内存"


def wechat_pid() -> int:
    out = subprocess.run(["/usr/bin/pgrep", "-x", "WeChat"], capture_output=True, text=True).stdout.split()
    return int(out[0]) if out else 0


# ---------- 定位与读取 ----------

def months(ts: int) -> list:
    """消息当月优先，再看前后各一个月（时区、跨月零点附近）。"""
    d = datetime.fromtimestamp(ts)
    y, m = d.year, d.month
    return [f"{y:04d}-{m:02d}", f"{y - (m == 1):04d}-{(m - 2) % 12 + 1:02d}", f"{y + (m == 12):04d}-{m % 12 + 1:02d}"]


def month_dirs(base: Path) -> list:
    """base 下所有「年-月」目录名，新的在前（带 2s + mtime_ns 缓存）。"""
    try:
        st = os.stat(base)
    except OSError:
        return []
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _MONTH_DIRS_CACHE.get(base)
        if cached is not None and now < cached[0] and cached[1] == st.st_mtime_ns:
            return cached[2]
    try:
        with os.scandir(base) as it:
            res = sorted((e.name for e in it if MONTH.fullmatch(e.name) and e.is_dir()), reverse=True)
    except OSError:
        return []
    with _CACHE_LOCK:
        if len(_MONTH_DIRS_CACHE) >= 1024:
            _MONTH_DIRS_CACHE.clear()
        _MONTH_DIRS_CACHE[base] = (now + DIR_TTL, st.st_mtime_ns, res)
    return res


def _dir_files(folder: Path) -> frozenset[str]:
    """folder 下普通文件名的集合（2s TTL + mtime_ns 校验），把大量逐后缀 stat 降为 O(1) 集合查找。"""
    try:
        st = os.stat(folder)
    except OSError:
        return frozenset()
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _DIR_FILES_CACHE.get(folder)
        if cached is not None and now < cached[0] and cached[1] == st.st_mtime_ns:
            return cached[2]
    try:
        with os.scandir(folder) as it:
            names = frozenset(e.name for e in it if e.is_file())
    except OSError:
        return frozenset()
    with _CACHE_LOCK:
        if len(_DIR_FILES_CACHE) >= 2048:
            _DIR_FILES_CACHE.clear()
        _DIR_FILES_CACHE[folder] = (now + DIR_TTL, st.st_mtime_ns, names)
    return names


def locate(msg: Path, chat: str, ts: int, md5s, kind: str, all_months: bool = False) -> str | None:
    """消息 → 媒体文件不带后缀的相对路径；找不到返回 None。md5s 是候选文件名。
    all_months=True 时不限消息当月前后，找这个会话（视频是整个 video 目录）的所有月份。"""
    unique_md5s = list(dict.fromkeys(md5s))
    if not unique_md5s:
        return None
    chat_hash = hashlib.md5(chat.encode()).hexdigest()
    base = msg / "attach" / chat_hash if kind == "img" else msg / "video"
    cand_months = month_dirs(base) if all_months else months(ts)
    if not cand_months:
        return None
    suffixes = THUMB_FIRST if kind == "img" else (".mp4", "_thumb.jpg")
    month_sets = {
        m: _dir_files((base / m / "Img") if kind == "img" else (base / m))
        for m in cand_months
    }
    for md5 in unique_md5s:
        for month in cand_months:
            files = month_sets[month]
            if files and any((md5 + s) in files for s in suffixes):
                return f"attach/{chat_hash}/{month}/Img/{md5}" if kind == "img" else f"video/{month}/{md5}"
    return None


def image(msg: Path, rel: str, full: bool, key) -> tuple:
    """解密后的图片 (字节, MIME)。浏览器显示不了的（如微信的 wxgf 格式）换下一个版本。缩略图走 64 项 / <=16 MB 的线程安全 LRU。"""
    global _thumb_bytes
    if not IMG.fullmatch(rel):
        raise MediaError("路径不对")
    aes, xor = key or (None, None)
    lru_key = (str(msg), rel, aes, xor) if not full else None
    if lru_key is not None:
        with _THUMB_LOCK:
            hit = _THUMB_LRU.get(lru_key)
            if hit is not None:
                _THUMB_LRU.move_to_end(lru_key)
                return hit
    for suffix in FULL_FIRST if full else THUMB_FIRST:
        path = msg / (rel + suffix)
        try:
            if path.stat().st_size > MAX_FILE:
                continue
            raw = decrypt_dat(path.read_bytes(), aes, xor)
        except (OSError, MediaError):
            continue
        mime = sniff(raw)
        if mime:
            if lru_key is not None and 0 < len(raw) <= THUMB_LRU_BYTES // 2:
                with _THUMB_LOCK:
                    old = _THUMB_LRU.pop(lru_key, None)
                    if old is not None:
                        _thumb_bytes -= len(old[0])
                    while _THUMB_LRU and (len(_THUMB_LRU) >= THUMB_LRU_MAX or _thumb_bytes + len(raw) > THUMB_LRU_BYTES):
                        _, evicted = _THUMB_LRU.popitem(last=False)
                        _thumb_bytes -= len(evicted[0])
                    _THUMB_LRU[lru_key] = (raw, mime)
                    _thumb_bytes += len(raw)
            return raw, mime
    raise MediaError("图片不存在或解不开")


def video(msg: Path, rel: str, thumb: bool, key=None):
    """视频文件路径，或缩略图 (字节, MIME)。缩略图一般是明文 JPEG，不是的话按 .dat 解一次。"""
    if not VIDEO.fullmatch(rel):
        raise MediaError("路径不对")
    if not thumb:
        path = msg / (rel + ".mp4")
        if not path.is_file():
            raise MediaError("视频不存在")
        return path
    try:
        raw = (msg / (rel + "_thumb.jpg")).read_bytes()[:MAX_FILE]
    except OSError:
        raise MediaError("缩略图不存在")
    if not sniff(raw):
        try:
            raw = decrypt_dat(raw, *(key or (None, None)))
        except MediaError:
            raise MediaError("缩略图格式不认识")
    mime = sniff(raw)
    if not mime:
        raise MediaError("缩略图格式不认识")
    return raw, mime


# ---------- 表情 ----------

def sticker_allowed(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return (parts.scheme in ("http", "https") and parts.port is None and not parts.username
                and bool(STICKER_HOST.search(parts.hostname or "")))
    except ValueError:
        return False


def sticker_token(content: str) -> str | None:
    """表情消息 XML → 控制台用的标记：候选地址（原图在前、缩略图在后）换行拼起来再 base64url。"""
    found = {}
    for attr, value in STICKER_ATTR.findall(content or ""):
        url = html.unescape(value).strip()
        if sticker_allowed(url):
            found.setdefault(attr, url)
    urls = [found[a] for a in ("cdnurl", "thumburl") if a in found]
    return _b64("\n".join(urls)) if urls else None


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def _unb64(token: str) -> str:
    try:
        return base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
    except ValueError:  # 含 UnicodeDecodeError
        raise MediaError("标记不对")


class _SameHosts(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not sticker_allowed(newurl):
            raise MediaError("表情地址跳出了腾讯的域名")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str) -> bytes:
    opener = urllib.request.build_opener(_SameHosts)
    with opener.open(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=10) as r:
        raw = r.read(MAX_STICKER + 1)
    if len(raw) > MAX_STICKER:
        raise MediaError("表情太大")
    return raw


def sticker(token: str) -> tuple:
    """按标记里的地址依次去取，第一个拿到图片的为准。"""
    if not STICKER_TOKEN.fullmatch(token or ""):
        raise MediaError("标记不对")
    for url in _unb64(token).split("\n"):
        if not sticker_allowed(url):
            continue
        try:
            raw = fetch(url)
        except (OSError, ValueError, MediaError):
            continue
        mime = sniff(raw)
        if mime:
            return raw, mime
    raise MediaError("表情取不到")



# ---------- 视频号 ----------
# 视频号消息（appmsg type 51）里只有腾讯 CDN 的地址：封面是普通图片；视频是加密的，解密的密钥不在聊天记录里，放不了。
# 微信给最近的视频号消息在 cache/<年-月>/Message/<会话 md5>/Thumb/<local_id>_<时间>_thumb.jpg 存了封面。
# 标记里先放本机那张（cache:年-月/会话/local_id_时间），再放 XML 里的封面地址，换行拼起来 base64url。

FINDER_LOCAL = re.compile(r"cache:(\d{4}-\d{2})/([0-9a-f]{32})/(\d{1,12})_(\d{1,12})")


def finder_thumb(msg: Path, chat_hash: str, local_id: int, ts: int) -> Path:
    month = datetime.fromtimestamp(ts).strftime("%Y-%m")
    return msg.parent / "cache" / month / "Message" / chat_hash / "Thumb" / f"{local_id}_{ts}_thumb.jpg"


def finder_token(msg: Path, chat_hash: str, local_id: int, ts: int, urls) -> str | None:
    lines = []
    if finder_thumb(msg, chat_hash, local_id, ts).is_file():
        lines.append(f"cache:{datetime.fromtimestamp(ts).strftime('%Y-%m')}/{chat_hash}/{local_id}_{ts}")
    lines += [u for u in dict.fromkeys(urls) if sticker_allowed(u)]
    return _b64("\n".join(lines)) if lines else None


def finder(msg: Path, token: str, full: bool = False) -> tuple:
    """缩略图先用本机那张，看大图先去取原尺寸的封面；哪个拿到图片算哪个。"""
    if not STICKER_TOKEN.fullmatch(token or ""):
        raise MediaError("标记不对")
    lines = _unb64(token).split("\n")
    local = [x for x in lines if x.startswith("cache:")]
    urls = [x for x in lines if not x.startswith("cache:")]
    for line in urls + local if full else local + urls:
        try:
            if line.startswith("cache:"):
                m = FINDER_LOCAL.fullmatch(line)
                if not m:
                    continue
                month, chat, local_id, ts = m.groups()
                path = msg.parent / "cache" / month / "Message" / chat / "Thumb" / f"{local_id}_{ts}_thumb.jpg"
                if path.stat().st_size > MAX_STICKER:
                    continue
                raw = path.read_bytes()
            elif sticker_allowed(line):
                raw = fetch(line)
            else:
                continue
        except (OSError, ValueError, MediaError):
            continue
        mime = sniff(raw)
        if mime:
            return raw, mime
    raise MediaError("封面取不到")


# ---------- 文件、语音 ----------

def _plain_name(name: str) -> bool:
    return bool(name) and "/" not in name and "\x00" not in name and not name.startswith(".")


def file_token(msg: Path, ts: int, title: str, all_months: bool = False) -> str | None:
    """文件消息 → 标记「年-月/base64url(文件名)」；只认名字完全一样的文件，默认只找消息当月前后。"""
    name = (title or "").strip()
    if not _plain_name(name):
        return None
    file_base = msg / "file"
    for month in month_dirs(file_base) if all_months else months(ts):
        if name in _dir_files(file_base / month):
            return f"{month}/{_b64(name)}"
    return None


def from_hardlink(msg: Path, kind: str, name: str, dir1: str, dir2: str) -> str | None:
    """hardlink.db 查到的一行 → 跟 locate / file_token 一样的标记；格式不对或文件不在就 None。
    图片在 attach/<dir1>/<dir2>/Img/<name>，视频在 video/<dir1>/<name>，文件在 file/<dir1>/<name>。"""
    name, dir1, dir2 = name or "", dir1 or "", dir2 or ""
    if kind == "img":
        rel = f"attach/{dir1}/{dir2}/Img/" + re.sub(r"(_t|_h)?\.dat$", "", name)
        ok = IMG.fullmatch(rel) and any((msg / (rel + s)).is_file() for s in THUMB_FIRST)
    elif kind == "video":
        rel = f"video/{dir1}/" + re.sub(r"(_thumb\.jpg|_raw\.mp4|\.mp4|\.jpg)$", "", name)
        ok = VIDEO.fullmatch(rel) and any((msg / (rel + s)).is_file() for s in (".mp4", "_thumb.jpg"))
    else:
        rel = f"{dir1}/{_b64(name)}"
        ok = MONTH.fullmatch(dir1) and _plain_name(name) and (msg / "file" / dir1 / name).is_file()
    return rel if ok else None


def file_path(msg: Path, token: str) -> Path:
    m = FILE_TOKEN.fullmatch(token or "")
    if not m:
        raise MediaError("标记不对")
    name = _unb64(m[2])
    if not _plain_name(name):
        raise MediaError("文件名不对")
    path = msg / "file" / m[1] / name
    if not path.is_file():
        raise MediaError("文件不在本机")
    return path


def silk_to_wav(data: bytes) -> bytes:
    """微信语音（开头多一个 0x02 的 SILK v3）→ 24 kHz 单声道 WAV。silk-python 只装在 .venv 里。"""
    import pysilk
    if data[:1] == b"\x02" and data[1:10] == SILK:
        data = data[1:]
    if not data.startswith(SILK):
        raise MediaError("不是 SILK 语音")
    pcm = io.BytesIO()
    pysilk.decode(io.BytesIO(data), pcm, VOICE_RATE)
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(VOICE_RATE)
        w.writeframes(pcm.getvalue())
    return out.getvalue()


def main(argv: list) -> int:
    """python3 wechat_media.py key   获取图片密钥（推导不出时用 sudo 扫描微信内存）
    sudo python3 wechat_media.py scan <pid> <密文块hex>...   内部用，以 root 扫描，打印找到的密钥"""
    if argv[:1] == ["scan"] and len(argv) >= 3:
        key = scan_memory(int(argv[1]), [bytes.fromhex(b) for b in argv[2:]])
        print(key.decode() if key else "")
        return 0 if key else 1
    if argv[:1] == ["key"]:
        msg = msg_dir()
        if not msg:
            print("没有 ~/.wechat-cli/config.json，先完成初始化")
            return 1

        def scan(pid, blocks):
            out = subprocess.run(["sudo", sys.executable, "-I", os.path.abspath(__file__), "scan", str(pid),
                                  *(b.hex() for b in blocks)], stdout=subprocess.PIPE, text=True).stdout
            return out.strip().encode() or None
        try:
            print("图片密钥已保存（来源：%s）" % obtain_key(msg, scan))
            return 0
        except MediaError as e:
            print(e)
            return 1
    print(main.__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
