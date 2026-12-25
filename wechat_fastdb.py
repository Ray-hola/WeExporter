"""增量 WAL 数据库解密缓存 + 常驻进程内微信只读查询引擎。

1. FastDBCache：
   - 私有 0700 缓存目录（/tmp/weexporter-dbcache-<uid>）；
   - 基础库 <hash>.base.db 采用 macOS libSystem CommonCrypto CCCrypt (AES-256-CBC) + 1 MB 批读解密，
     比逐页分配 Python AES 对象快约 10 倍；
   - 工作库 <hash>.db 采用 APFS clonefile 零拷贝写时复制（不支持时回退 shutil.copyfile）；
   - 增量 WAL Delta 快速路径：当主库 (mtime_ns, size) 与 -wal 头 (salt1, salt2) 未变且 wal_size >= wal_applied_offset 时，
     若无新增帧则 0 I/O 直接返回；若有新增帧则直接 seek 到 wal_applied_offset 仅解密并覆写新增的 4 KB 页。
2. WeChatInProcessReader：
   - 当控制台本身运行在虚拟环境 / 打包环境的 Python 内时，直接在进程内复用已加载的上游模块、FastDBCache、
     联系人表、分片表集合与 Name2Id 映射（按源库与 -wal 的 mtime_ns/size 自动失效），省去每次查询起 Python 子进程的开销。
"""
from __future__ import annotations

from contextlib import closing
import ctypes
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import sqlite3
import stat
import struct
import sys
import tempfile
import threading

PAGE_SZ = 4096
KEY_SZ = 32
SALT_SZ = 16
RESERVE_SZ = 80  # IV(16) + HMAC-SHA512(64)
ENC_END = PAGE_SZ - RESERVE_SZ  # 4016
PAGE1_ENC_LEN = ENC_END - SALT_SZ  # 4000
SQLITE_HDR = b"SQLite format 3\x00"
ZERO_RESERVE = b"\x00" * RESERVE_SZ
WAL_HEADER_SZ = 32
WAL_FRAME_HEADER_SZ = 24
WAL_FRAME_SZ = WAL_FRAME_HEADER_SZ + PAGE_SZ  # 4120
BATCH_PAGES = 256  # 256 * 4096 = 1 MB
BATCH_BYTES = BATCH_PAGES * PAGE_SZ
MAX_PGNO = 4_000_000  # 支持最大 16 GB 单库

_HERE = Path(__file__).resolve().parent
_LIB = None
_LIB_LOCK = threading.Lock()


def _init_lib():
    """绑定 macOS libSystem.B.dylib 的 CCCrypt 与 clonefile；非 macOS 返回 None 走兜底。"""
    global _LIB
    if _LIB is not None:
        return _LIB
    with _LIB_LOCK:
        if _LIB is not None:
            return _LIB
        try:
            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            lib.CCCrypt.argtypes = [
                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                ctypes.c_void_p, ctypes.c_size_t,
                ctypes.c_void_p, ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_size_t),
            ]
            lib.CCCrypt.restype = ctypes.c_int32
            lib.clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
            lib.clonefile.restype = ctypes.c_int32
            _LIB = lib
        except OSError:
            _LIB = False
    return _LIB


def clone_or_copy(src: str | Path, dst: str | Path) -> bool:
    """用 APFS clonefile 零拷贝克隆 src -> dst（覆盖已有 dst）；失败回退 shutil.copyfile。返回是否走了 clonefile。"""
    src_s, dst_s = str(src), str(dst)
    tmp = f"{dst_s}.clone.{os.getpid()}.{threading.get_ident()}"
    try:
        os.unlink(tmp)
    except FileNotFoundError:
        pass
    used_clone = False
    lib = _init_lib()
    if lib:
        rc = lib.clonefile(os.fsencode(src_s), os.fsencode(tmp), 0)
        if rc == 0:
            used_clone = True
    try:
        if not used_clone:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fout, open(src_s, "rb") as fin:
                shutil.copyfileobj(fin, fout, BATCH_BYTES)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dst_s)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return used_clone


def decrypt_page_fast(enc_key: bytes, page_data: bytes | bytearray | memoryview, pgno: int) -> bytes:
    """解密单个 4096 字节的 SQLCipher 4 页，与上游 crypto.decrypt_page 字节级一致。"""
    lib = _init_lib()
    raw = bytes(page_data) if isinstance(page_data, memoryview) else page_data
    if lib:
        in_arr = (ctypes.c_char * PAGE_SZ).from_buffer_copy(raw) if isinstance(raw, bytes) else (ctypes.c_char * PAGE_SZ).from_buffer(raw)
        out_buf = bytearray(PAGE_SZ)
        out_arr = (ctypes.c_char * PAGE_SZ).from_buffer(out_buf)
        in_base = ctypes.addressof(in_arr)
        out_base = ctypes.addressof(out_arr)
        key_arr = (ctypes.c_char * KEY_SZ).from_buffer_copy(enc_key)
        moved = ctypes.c_size_t()
        if pgno == 1:
            rc = lib.CCCrypt(1, 0, 0, key_arr, KEY_SZ, in_base + ENC_END,
                             in_base + SALT_SZ, PAGE1_ENC_LEN, out_base + SALT_SZ, PAGE1_ENC_LEN, ctypes.byref(moved))
            if rc != 0:
                raise RuntimeError(f"CCCrypt failed: {rc}")
            out_buf[:SALT_SZ] = SQLITE_HDR
        else:
            rc = lib.CCCrypt(1, 0, 0, key_arr, KEY_SZ, in_base + ENC_END,
                             in_base, ENC_END, out_base, ENC_END, ctypes.byref(moved))
            if rc != 0:
                raise RuntimeError(f"CCCrypt failed: {rc}")
        return bytes(out_buf)

    from Crypto.Cipher import AES
    b = bytes(raw)
    iv = b[ENC_END:ENC_END + 16]
    if pgno == 1:
        dec = AES.new(enc_key, AES.MODE_CBC, iv).decrypt(b[SALT_SZ:ENC_END])
        return SQLITE_HDR + dec + ZERO_RESERVE
    dec = AES.new(enc_key, AES.MODE_CBC, iv).decrypt(b[:ENC_END])
    return dec + ZERO_RESERVE


def full_decrypt_fast(db_path: str | Path, out_path: str | Path, enc_key: bytes) -> int:
    """1 MB 批读 + CommonCrypto 零分配缓冲整库解密，原子替换到 out_path（权限 0600）。返回总页数。"""
    db_s, out_s = str(db_path), str(out_path)
    file_size = os.path.getsize(db_s)
    total_pages = file_size // PAGE_SZ
    os.makedirs(os.path.dirname(out_s), mode=0o700, exist_ok=True)
    tmp = f"{out_s}.tmp.{os.getpid()}.{threading.get_ident()}"
    lib = _init_lib()

    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with open(db_s, "rb") as fin, os.fdopen(fd, "wb") as fout:
            if total_pages == 0:
                pass
            elif lib:
                in_buf = bytearray(BATCH_BYTES)
                out_buf = bytearray(BATCH_BYTES)  # 末尾 80 字节 reserve 区初始化为 0 后永不覆写
                in_arr = (ctypes.c_char * BATCH_BYTES).from_buffer(in_buf)
                out_arr = (ctypes.c_char * BATCH_BYTES).from_buffer(out_buf)
                in_base = ctypes.addressof(in_arr)
                out_base = ctypes.addressof(out_arr)
                key_arr = (ctypes.c_char * KEY_SZ).from_buffer_copy(enc_key)
                moved = ctypes.c_size_t()
                byref_moved = ctypes.byref(moved)
                in_view = memoryview(in_buf)
                out_view = memoryview(out_buf)

                done = 0
                while done < total_pages:
                    want_pages = min(BATCH_PAGES, total_pages - done)
                    want_bytes = want_pages * PAGE_SZ
                    got = 0
                    while got < want_bytes:
                        n = fin.readinto(in_view[got:want_bytes])
                        if not n:
                            break
                        got += n
                    if got == 0:
                        break
                    rem = got % PAGE_SZ
                    if rem:
                        pad = PAGE_SZ - rem
                        in_view[got:got + pad] = b"\x00" * pad
                        got += pad
                    pages = got // PAGE_SZ
                    for i in range(pages):
                        pgno = done + i + 1
                        off = i * PAGE_SZ
                        if pgno == 1:
                            rc = lib.CCCrypt(1, 0, 0, key_arr, KEY_SZ, in_base + off + ENC_END,
                                             in_base + off + SALT_SZ, PAGE1_ENC_LEN,
                                             out_base + off + SALT_SZ, PAGE1_ENC_LEN, byref_moved)
                            if rc != 0:
                                raise RuntimeError(f"CCCrypt failed: {rc}")
                            out_view[off:off + SALT_SZ] = SQLITE_HDR
                        else:
                            rc = lib.CCCrypt(1, 0, 0, key_arr, KEY_SZ, in_base + off + ENC_END,
                                             in_base + off, ENC_END, out_base + off, ENC_END, byref_moved)
                            if rc != 0:
                                raise RuntimeError(f"CCCrypt failed: {rc}")
                    fout.write(out_view[:pages * PAGE_SZ])
                    done += pages
            else:
                for pgno in range(1, total_pages + 1):
                    page = fin.read(PAGE_SZ)
                    if not page:
                        break
                    if len(page) < PAGE_SZ:
                        page = page + b"\x00" * (PAGE_SZ - len(page))
                    fout.write(decrypt_page_fast(enc_key, page, pgno))
        os.chmod(tmp, 0o600)
        os.replace(tmp, out_s)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return total_pages


def read_wal_header(wal_path: str | Path) -> tuple[int, int, int] | None:
    """读取 -wal 文件的大小和 (salt1, salt2)。不存在返回 None；不足 32 字节返回 (wal_size, 0, 0)。"""
    try:
        st = os.stat(wal_path)
    except OSError:
        return None
    if st.st_size < WAL_HEADER_SZ:
        return st.st_size, 0, 0
    try:
        with open(wal_path, "rb") as wf:
            hdr = wf.read(WAL_HEADER_SZ)
    except OSError:
        return None
    if len(hdr) < WAL_HEADER_SZ:
        return len(hdr), 0, 0
    salt1, salt2 = struct.unpack_from(">II", hdr, 16)
    return st.st_size, salt1, salt2


def apply_wal_delta(wal_path: str | Path, out_path: str | Path, enc_key: bytes,
                    wal_salt1: int, wal_salt2: int, start_offset: int = WAL_HEADER_SZ,
                    wal_size: int | None = None) -> tuple[int, int]:
    """从 start_offset（>=32 且按帧对齐）起增量解密新增 WAL 帧并覆写到 out_path。

    返回 (patched_frames, next_applied_offset)：
    - next_applied_offset 停在连续匹配 (wal_salt1, wal_salt2) 的帧末尾（即遇到第一帧旧代残留 salt 时停在该槽位，
      兼容 SQLite 复用未截断的 -wal 文件；若后续帧仍有匹配当前 salt 的也会照上游 decrypt_wal 一并补丁）。
    """
    if wal_size is None:
        try:
            wal_size = os.path.getsize(wal_path)
        except OSError:
            return 0, start_offset
    if wal_size <= WAL_HEADER_SZ:
        return 0, WAL_HEADER_SZ if wal_size == WAL_HEADER_SZ else 0
    if start_offset < WAL_HEADER_SZ or (start_offset - WAL_HEADER_SZ) % WAL_FRAME_SZ != 0:
        start_offset = WAL_HEADER_SZ

    aligned_end = WAL_HEADER_SZ + ((wal_size - WAL_HEADER_SZ) // WAL_FRAME_SZ) * WAL_FRAME_SZ
    if aligned_end <= start_offset:
        return 0, start_offset

    patched = 0
    contiguous_end = start_offset
    saw_mismatch = False
    chunk_frames = 256  # 每次最多读约 1 MB 的 WAL 帧
    chunk_bytes = chunk_frames * WAL_FRAME_SZ

    with open(wal_path, "rb") as wf, open(out_path, "r+b") as df:
        wf.seek(start_offset)
        pos = start_offset
        while pos < aligned_end:
            to_read = min(chunk_bytes, aligned_end - pos)
            buf = wf.read(to_read)
            if len(buf) < WAL_FRAME_SZ:
                break
            n_frames = len(buf) // WAL_FRAME_SZ
            view = memoryview(buf)
            for i in range(n_frames):
                foff = i * WAL_FRAME_SZ
                pgno, _, fsalt1, fsalt2 = struct.unpack_from(">IIII", view, foff)
                if fsalt1 != wal_salt1 or fsalt2 != wal_salt2:
                    saw_mismatch = True
                    continue
                if not saw_mismatch:
                    contiguous_end = pos + foff + WAL_FRAME_SZ
                if pgno == 0 or pgno > MAX_PGNO:
                    continue
                dec = decrypt_page_fast(enc_key, view[foff + WAL_FRAME_HEADER_SZ:foff + WAL_FRAME_SZ], pgno)
                df.seek((pgno - 1) * PAGE_SZ)
                df.write(dec)
                patched += 1
            pos += n_frames * WAL_FRAME_SZ
            if len(buf) < to_read:
                break
    return patched, contiguous_end


def _is_safe_rel_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    return ".." not in posixpath.normpath(normalized).split("/")


def _key_path_variants(rel_path: str) -> list[str]:
    normalized = rel_path.replace("\\", "/")
    variants = []
    for candidate in (rel_path, normalized, normalized.replace("/", "\\"), normalized.replace("/", os.sep)):
        if candidate not in variants:
            variants.append(candidate)
    return variants


def _get_key_info(keys: dict, rel_path: str) -> dict | None:
    if not _is_safe_rel_path(rel_path):
        return None
    for candidate in _key_path_variants(rel_path):
        if candidate in keys and not candidate.startswith("_"):
            return keys[candidate]
    return None


def ensure_private_cache_dir(path: Path) -> Path:
    """确保缓存目录是当前用户独占的 0700 真目录（拒绝符号链接或他人目录）。"""
    path = Path(path)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"缓存目录不是普通文件夹: {path}")
    if st.st_uid != os.getuid():
        raise RuntimeError(f"缓存目录所有者不匹配: {path}")
    if (st.st_mode & 0o777) != 0o700:
        os.chmod(path, 0o700)
    return path


class FastDBCache:
    """兼容上游 wechat_cli.core.db_cache.DBCache 接口的增量 WAL 解密缓存。"""

    DEFAULT_CACHE_DIR = Path(tempfile.gettempdir()) / f"weexporter-dbcache-{os.getuid()}"

    def __init__(self, all_keys: dict, db_dir: str, cache_dir: str | Path | None = None):
        self._all_keys = all_keys or {}
        self._db_dir = str(db_dir)
        self._cache_dir = ensure_private_cache_dir(Path(cache_dir) if cache_dir is not None else self.DEFAULT_CACHE_DIR)
        self._meta_file = self._cache_dir / "_meta.json"
        self._lock_file = self._cache_dir / "_meta.lock"
        self._lock = threading.RLock()
        # key_hash -> {base_mt, base_sz, db_mt, db_sz, salt1, salt2, wal_off}
        self._state: dict[str, dict] = {}
        self.stats = {"hits": 0, "wal_deltas": 0, "wal_frames": 0, "clones": 0, "full_decrypts": 0}
        self._load_meta()

    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    def _key_hash(self, rel_key: str) -> str:
        norm = rel_key.replace("\\", "/").strip("/")
        raw = f"{os.path.abspath(self._db_dir)}\0{norm}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def _paths(self, key_hash: str) -> tuple[Path, Path]:
        return self._cache_dir / f"{key_hash}.base.db", self._cache_dir / f"{key_hash}.db"

    def _load_meta(self) -> None:
        if not self._meta_file.is_file():
            return
        try:
            data = json.loads(self._meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(data, dict):
            self._state = {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}

    def _save_meta(self) -> None:
        tmp = self._cache_dir / f"._meta.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self._state, f, separators=(",", ":"))
            os.replace(tmp, self._meta_file)
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def get(self, rel_key: str) -> str | None:
        key_info = _get_key_info(self._all_keys, rel_key)
        if not key_info or not isinstance(key_info.get("enc_key"), str):
            return None
        rel_path = rel_key.replace("\\", "/").replace("/", os.sep)
        db_path = os.path.join(self._db_dir, rel_path)
        wal_path = db_path + "-wal"
        try:
            db_st = os.stat(db_path)
        except OSError:
            return None
        db_mt, db_sz = db_st.st_mtime_ns, db_st.st_size
        enc_key = bytes.fromhex(key_info["enc_key"])
        khash = self._key_hash(rel_key)
        base_path, work_path = self._paths(khash)

        with self._lock:
            ensure_private_cache_dir(self._cache_dir)
            lock_fd = os.open(self._lock_file, os.O_WRONLY | os.O_CREAT, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX)
                if not self._state and self._meta_file.is_file():
                    self._load_meta()
                meta = self._state.get(khash) or {}
                wal_info = read_wal_header(wal_path)
                if wal_info is None:
                    wal_size, salt1, salt2, aligned_wal = 0, 0, 0, 0
                elif wal_info[0] < WAL_HEADER_SZ:
                    wal_size, salt1, salt2, aligned_wal = wal_info[0], 0, 0, 0
                else:
                    wal_size, salt1, salt2 = wal_info
                    aligned_wal = WAL_HEADER_SZ + ((wal_size - WAL_HEADER_SZ) // WAL_FRAME_SZ) * WAL_FRAME_SZ

                base_ok = (
                    meta.get("base_mt") == db_mt
                    and meta.get("base_sz") == db_sz
                    and base_path.is_file()
                )
                work_ok = (
                    base_ok
                    and meta.get("db_mt") == db_mt
                    and meta.get("db_sz") == db_sz
                    and work_path.is_file()
                )

                # 1. 主库本身变了（发生 checkpoint 或首次读取）：重解主库到 base.db，再克隆到 work.db 并应用当前 WAL
                if not base_ok:
                    full_decrypt_fast(db_path, base_path, enc_key)
                    self.stats["full_decrypts"] += 1
                    clone_or_copy(base_path, work_path)
                    self.stats["clones"] += 1
                    wal_off = 0
                    if aligned_wal > WAL_HEADER_SZ:
                        frames, wal_off = apply_wal_delta(wal_path, work_path, enc_key, salt1, salt2, WAL_HEADER_SZ, wal_size)
                        if frames:
                            self.stats["wal_deltas"] += 1
                            self.stats["wal_frames"] += frames
                    elif aligned_wal == WAL_HEADER_SZ:
                        wal_off = WAL_HEADER_SZ
                    self._state[khash] = {
                        "base_mt": db_mt, "base_sz": db_sz,
                        "db_mt": db_mt, "db_sz": db_sz,
                        "salt1": salt1, "salt2": salt2, "wal_off": wal_off,
                    }
                    self._save_meta()
                    return str(work_path)

                prev_off = int(meta.get("wal_off") or 0)
                prev_s1 = int(meta.get("salt1") or 0)
                prev_s2 = int(meta.get("salt2") or 0)

                # 2. 主库未变且 work.db 有效：检查增量 WAL 快速路径
                if work_ok:
                    # 2a. 当前没有有效 WAL 帧（无 -wal 或仅 32B 头）
                    if aligned_wal <= WAL_HEADER_SZ:
                        if prev_off <= WAL_HEADER_SZ:
                            # 之前也没打过任何帧补丁：0 I/O 直接命中
                            self.stats["hits"] += 1
                            if (prev_s1, prev_s2, prev_off) != (salt1, salt2, aligned_wal):
                                meta.update(salt1=salt1, salt2=salt2, wal_off=aligned_wal)
                                self._state[khash] = meta
                                self._save_meta()
                            return str(work_path)
                        # 之前打过帧补丁但现在 -wal 被清空/截断了：从干净 base.db 重新克隆
                    else:
                        # 2b. 当前有 WAL 帧（aligned_wal > 32）
                        can_append = (
                            prev_off == 0
                            or (
                                prev_off >= WAL_HEADER_SZ
                                and (prev_off - WAL_HEADER_SZ) % WAL_FRAME_SZ == 0
                                and (prev_s1, prev_s2) == (salt1, salt2)
                                and aligned_wal >= prev_off
                            )
                        )
                        if can_append:
                            if aligned_wal == prev_off and (prev_s1, prev_s2) == (salt1, salt2):
                                self.stats["hits"] += 1
                                return str(work_path)
                            start_off = WAL_HEADER_SZ if prev_off == 0 else prev_off
                            frames, new_off = apply_wal_delta(wal_path, work_path, enc_key, salt1, salt2, start_off, wal_size)
                            if frames == 0 and new_off == prev_off and (prev_s1, prev_s2) == (salt1, salt2):
                                self.stats["hits"] += 1
                                return str(work_path)
                            self.stats["wal_deltas"] += 1
                            self.stats["wal_frames"] += frames
                            meta.update(salt1=salt1, salt2=salt2, wal_off=new_off)
                            self._state[khash] = meta
                            self._save_meta()
                            return str(work_path)

                # 3. -wal 收缩、消失、轮换了 salt 或 work.db 丢失：从干净 base.db 零拷贝克隆并从头应用当前 WAL
                clone_or_copy(base_path, work_path)
                self.stats["clones"] += 1
                wal_off = 0
                if aligned_wal > WAL_HEADER_SZ:
                    frames, wal_off = apply_wal_delta(wal_path, work_path, enc_key, salt1, salt2, WAL_HEADER_SZ, wal_size)
                    if frames:
                        self.stats["wal_deltas"] += 1
                        self.stats["wal_frames"] += frames
                elif aligned_wal == WAL_HEADER_SZ:
                    wal_off = WAL_HEADER_SZ
                self._state[khash] = {
                    "base_mt": db_mt, "base_sz": db_sz,
                    "db_mt": db_mt, "db_sz": db_sz,
                    "salt1": salt1, "salt2": salt2, "wal_off": wal_off,
                }
                self._save_meta()
                return str(work_path)
            finally:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)

    def cleanup(self) -> None:
        with self._lock:
            self._save_meta()


def install_fastdb(db_cache_mod, context_mod=None) -> None:
    """把上游 wechat_cli.core.db_cache.DBCache（及 context.DBCache）替换成 FastDBCache。"""
    db_cache_mod.DBCache = FastDBCache
    if context_mod is not None:
        context_mod.DBCache = FastDBCache


# ---------- 常驻进程内微信只读查询引擎 ----------

_IMPORT_LOCK = threading.Lock()
_UPSTREAM = None


def load_upstream_core():
    """加载上游 wechat_cli.core 模块组，临时避开项目根目录（防残留旧版 wechat_cli.py 遮挡）。不可用返回 None。"""
    global _UPSTREAM
    if _UPSTREAM is not None:
        return _UPSTREAM or None
    with _IMPORT_LOCK:
        if _UPSTREAM is not None:
            return _UPSTREAM or None
        saved_path = list(sys.path)
        try:
            existing = sys.modules.get("wechat_cli")
            if existing is not None and not hasattr(existing, "__path__"):
                sys.modules.pop("wechat_cli", None)
            sys.path[:] = [p for p in sys.path if Path(p or os.getcwd()).resolve() != _HERE]
            from wechat_cli.core import config, contacts, context, db_cache, key_utils, messages
            install_fastdb(db_cache, context)
            _UPSTREAM = (config, contacts, context, db_cache, key_utils, messages)
        except Exception:
            _UPSTREAM = False
        finally:
            sys.path[:] = saved_path
    return _UPSTREAM or None


def _file_sig(path: str | Path) -> tuple[int, int]:
    try:
        st = os.stat(path)
        return st.st_mtime_ns, st.st_size
    except OSError:
        return -1, -1


def _db_wal_sig(db_path: str | Path) -> tuple[int, int, int, int]:
    d_mt, d_sz = _file_sig(db_path)
    w_mt, w_sz = _file_sig(f"{db_path}-wal")
    return d_mt, d_sz, w_mt, w_sz


MSG_DB = re.compile(r"(?:biz_)?message_\d+\.db")


def unkeyed_msg_dbs(config_file: str | Path | None = None) -> list[str]:
    """磁盘上有、密钥文件里没有的消息库（message/ 下的 message_N.db、biz_message_N.db，相对 db_dir 的路径）。
    密钥按库一把、只在提取时取一次；微信写满一个分片会新建一个库，它的密钥要重新提取才有，没有就读不到里面的消息。
    配置、密钥文件、库目录读不到时返回 []（判断不了，不拦）。配置同读库（_refresh、上游 --config）：没给就看 WECHAT_CLI_CONFIG，
    再没有是 ~/.wechat-cli/config.json；keys_file 没写时同上游，用配置旁边的 all_keys.json。"""
    cfg_path = Path(config_file or os.environ.get("WECHAT_CLI_CONFIG") or Path.home() / ".wechat-cli" / "config.json")
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        keys = json.loads(Path(cfg.get("keys_file") or cfg_path.parent / "all_keys.json").read_text(encoding="utf-8"))
        names = os.listdir(Path(cfg["db_dir"]) / "message")
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return []
    if not isinstance(keys, dict):
        return []
    have = {k.replace("\\", "/") for k in keys if not k.startswith("_")}
    return sorted("message/" + n for n in names if MSG_DB.fullmatch(n) and "message/" + n not in have)


def db_fingerprint(db_dir: str | Path) -> tuple | None:
    """采集 session.db[-wal] 与 message_N.db[-wal] 的 (mtime_ns, size) 指纹，供监控轮询 0 查询快速跳过。"""
    root = Path(db_dir)
    if not root.is_dir():
        return None
    items: list[tuple[str, int, int]] = []
    sess_dir = root / "session"
    for name in ("session.db", "session.db-wal"):
        mt, sz = _file_sig(sess_dir / name)
        if mt >= 0:
            items.append((f"s/{name}", mt, sz))
    msg_dir = root / "message"
    if msg_dir.is_dir():
        try:
            with os.scandir(msg_dir) as it:
                entries = []
                for e in it:
                    if e.name.startswith("message_") and (e.name.endswith(".db") or e.name.endswith(".db-wal")):
                        try:
                            st = e.stat()
                            entries.append((e.name, st.st_mtime_ns, st.st_size))
                        except OSError:
                            continue
                entries.sort()
                items.extend(entries)
        except OSError:
            return None
    return tuple(items) if items else None


class WeChatInProcessReader:
    """线程安全的进程内查询器：复用 FastDBCache、联系人缓存、分片表集合与 Name2Id 缓存。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._cfg_sig = None
        self._cfg = None
        self._db_dir = ""
        self._decrypted_dir = ""
        self._all_keys = {}
        self._msg_db_keys: list[str] = []
        self._cache: FastDBCache | None = None
        self._contact_sig = None
        # rel_key -> {"sig": ..., "path": str, "tables": frozenset, "name2id": dict, "max_ct": dict}
        self._shards: dict[str, dict] = {}
        # decrypted_db_path -> ((mtime_ns, size), name2id_dict)
        self._name2id_by_path: dict[str, tuple[tuple[int, int], dict[int, str]]] = {}
        self._hooks_installed = False
        self._active_mode = "plain"  # "plain" | "media" | "records"

    def _ensure_hooks(self, contacts, messages) -> None:
        if self._hooks_installed:
            return
        import wechat_cli_plus as plus
        import wechat_media

        plus.install(messages)
        plus.install_contacts(contacts)
        plus.install_media(
            messages,
            lambda: wechat_media.msg_dir(self._db_dir),
            lambda: self._cache.get("hardlink/hardlink.db") if self._cache else None,
            structured=False,
            mode_getter=lambda: self._active_mode,
        )

        orig_load_n2i = messages._load_name2id_maps

        def cached_load_name2id(conn):
            try:
                row = conn.execute("PRAGMA database_list").fetchone()
                db_path = row[2] if row and len(row) > 2 else ""
            except sqlite3.Error:
                db_path = ""
            if not db_path:
                return orig_load_n2i(conn)
            sig = _file_sig(db_path)
            cached = self._name2id_by_path.get(db_path)
            if cached is not None and cached[0] == sig:
                return cached[1]
            mapping = orig_load_n2i(conn)
            self._name2id_by_path[db_path] = (sig, mapping)
            return mapping

        messages._load_name2id_maps = cached_load_name2id
        self._hooks_installed = True

    def _refresh(self, env: dict | None = None):
        core = load_upstream_core()
        if not core:
            raise RuntimeError("upstream wechat_cli.core unavailable")
        config_mod, contacts, _, _, key_utils, messages = core
        self._ensure_hooks(contacts, messages)

        eff_env = env if env is not None else os.environ
        home = eff_env.get("HOME") or os.path.expanduser("~")
        cfg_path = eff_env.get("WECHAT_CLI_CONFIG") or os.path.join(home, ".wechat-cli", "config.json")
        cfg_mt, cfg_sz = _file_sig(cfg_path)

        cfg = config_mod.load_config(cfg_path)
        keys_file = cfg["keys_file"]
        if not os.path.exists(keys_file):
            raise FileNotFoundError(f"密钥文件不存在: {keys_file}")
        keys_mt, keys_sz = _file_sig(keys_file)
        sig = (cfg_path, cfg_mt, cfg_sz, keys_file, keys_mt, keys_sz, cfg["db_dir"], cfg["decrypted_dir"])

        if sig != self._cfg_sig:
            with open(keys_file, encoding="utf-8") as f:
                all_keys = key_utils.strip_key_metadata(json.load(f))
            if self._cache is None or self._db_dir != cfg["db_dir"] or self._all_keys != all_keys:
                self._cache = FastDBCache(all_keys, cfg["db_dir"])
                self._shards.clear()
                self._name2id_by_path.clear()
            self._cfg = cfg
            self._db_dir = cfg["db_dir"]
            self._decrypted_dir = cfg["decrypted_dir"]
            self._all_keys = all_keys
            self._msg_db_keys = messages.find_msg_db_keys(all_keys)
            self._cfg_sig = sig
            self._contact_sig = None

        pre_contact = os.path.join(self._decrypted_dir, "contact", "contact.db")
        src_contact = os.path.join(self._db_dir, "contact", "contact.db")
        c_sig = (self._db_dir, _file_sig(pre_contact), _db_wal_sig(src_contact))
        if c_sig != self._contact_sig:
            contacts._contact_names = None
            contacts._contact_full = None
            contacts._self_username = None
            self._contact_sig = c_sig

        return contacts, messages

    def _display_name_fn(self, contacts):
        db_dir, cache, dec_dir = self._db_dir, self._cache, self._decrypted_dir
        return lambda u, names: contacts.display_name_for_username(u, names, db_dir, cache, dec_dir)

    def _shard_info(self, rel_key: str) -> dict | None:
        rel_path = rel_key.replace("\\", "/").replace("/", os.sep)
        src_db = os.path.join(self._db_dir, rel_path)
        sig = _db_wal_sig(src_db)
        if sig[0] < 0:
            return None
        path = self._cache.get(rel_key)
        if not path:
            return None
        entry = self._shards.get(rel_key)
        if entry is not None and entry["sig"] == sig and entry["path"] == path:
            return entry
        with closing(sqlite3.connect(path)) as conn:
            tables = frozenset(
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'").fetchall()
                if isinstance(r[0], str)
            )
            name2id = {}
            try:
                for rowid, uname in conn.execute("SELECT rowid, user_name FROM Name2Id").fetchall():
                    if uname:
                        name2id[rowid] = uname
            except sqlite3.Error:
                pass
        self._name2id_by_path[path] = (_file_sig(path), name2id)
        entry = {"sig": sig, "path": path, "tables": tables, "name2id": name2id, "max_ct": {}}
        self._shards[rel_key] = entry
        return entry

    def _find_msg_tables(self, username: str, messages) -> list[dict]:
        table_hash = hashlib.md5(username.encode("utf-8")).hexdigest()
        table_name = f"Msg_{table_hash}"
        if not messages._is_safe_msg_table_name(table_name):
            return []
        matches = []
        for rel_key in self._msg_db_keys:
            shard = self._shard_info(rel_key)
            if not shard or table_name not in shard["tables"]:
                continue
            if table_name in shard["max_ct"]:
                max_ct = shard["max_ct"][table_name]
            else:
                try:
                    with closing(sqlite3.connect(shard["path"])) as conn:
                        max_ct = conn.execute(f"SELECT MAX(create_time) FROM [{table_name}]").fetchone()[0] or 0
                except sqlite3.Error:
                    continue
                shard["max_ct"][table_name] = max_ct
            matches.append({"db_path": shard["path"], "table_name": table_name, "max_create_time": max_ct})
        matches.sort(key=lambda x: x["max_create_time"], reverse=True)
        return matches

    def _resolve_chat_context(self, chat_name: str, contacts, messages) -> dict | None:
        username = contacts.resolve_username(chat_name, self._cache, self._decrypted_dir)
        if not username:
            return None
        names = contacts.get_contact_names(self._cache, self._decrypted_dir)
        display_name = names.get(username, username)
        tables = self._find_msg_tables(username, messages)
        if not tables:
            return {
                "query": chat_name, "username": username, "display_name": display_name,
                "db_path": None, "table_name": None, "message_tables": [],
                "is_group": "@chatroom" in username,
            }
        primary = tables[0]
        return {
            "query": chat_name, "username": username, "display_name": display_name,
            "db_path": primary["db_path"], "table_name": primary["table_name"],
            "message_tables": tables, "is_group": "@chatroom" in username,
        }

    def run_cli(self, args: tuple[str, ...], env: dict | None = None):
        """解析常见 JSON 查询命令并在进程内执行；不支持的子命令/参数返回 None 交由调用方回退 subprocess。"""
        parsed = _parse_cli_args(args)
        if parsed is None:
            return None
        cmd, opts = parsed
        eff_env = env if env is not None else os.environ
        if eff_env.get("WECHAT_PLUS_MEDIA_STATS") == "1":
            return None
        mode = "records" if eff_env.get("WECHAT_PLUS_JSON") == "1" else "media" if eff_env.get("WECHAT_PLUS_MEDIA") == "1" else "plain"

        import wechat_pipeline as pipeline

        with self._lock:
            prev_mode = self._active_mode
            self._active_mode = mode
            try:
                try:
                    contacts, messages = self._refresh(env)
                except PermissionError:
                    raise pipeline.PipelineError("读取微信数据失败：无法读取微信数据，请确认已授予磁盘访问权限并完成初始化")
                except Exception as e:
                    hint = str(e).strip().splitlines()[-1][:200] if str(e).strip() else type(e).__name__
                    raise pipeline.PipelineError("读取微信数据失败：" + hint)

                if cmd == "sessions":
                    return self._cmd_sessions(opts["limit"], contacts, messages, pipeline)
                if cmd == "history":
                    return self._cmd_history(opts, contacts, messages, pipeline)
                if cmd == "search":
                    return self._cmd_search(opts, contacts, messages, pipeline)
                return None
            except pipeline.PipelineError:
                raise
            except PermissionError:
                raise pipeline.PipelineError("读取微信数据失败：无法读取微信数据，请确认已授予磁盘访问权限并完成初始化")
            except Exception as e:
                hint = str(e).strip().splitlines()[-1][:200] if str(e).strip() else type(e).__name__
                raise pipeline.PipelineError("读取微信数据失败：" + hint)
            finally:
                self._active_mode = prev_mode

    def _cmd_sessions(self, limit: int, contacts, messages, pipeline) -> list[dict]:
        path = self._cache.get(os.path.join("session", "session.db"))
        if not path:
            raise pipeline.PipelineError("读取微信数据失败：错误: 无法解密 session.db")
        names = contacts.get_contact_names(self._cache, self._decrypted_dir)
        with closing(sqlite3.connect(path)) as conn:
            rows = conn.execute(
                """
                SELECT username, unread_count, summary, last_timestamp,
                       last_msg_type, last_msg_sender, last_sender_display_name
                FROM SessionTable
                WHERE last_timestamp > 0
                ORDER BY last_timestamp DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        results = []
        for username, unread, summary, ts, msg_type, sender, sender_name in rows:
            display = names.get(username, username)
            is_group = "@chatroom" in username
            if isinstance(summary, bytes):
                summary = messages.decompress_content(summary, 4) or "(压缩内容)"
            if isinstance(summary, str) and ":\n" in summary:
                summary = summary.split(":\n", 1)[1]
            sender_display = names.get(sender, sender_name or sender) if (is_group and sender) else ""
            results.append({
                "chat": display,
                "username": username,
                "is_group": is_group,
                "unread": unread or 0,
                "last_message": str(summary or ""),
                "msg_type": messages.format_msg_type(msg_type),
                "sender": sender_display,
                "timestamp": ts,
                "time": datetime.fromtimestamp(ts).strftime("%m-%d %H:%M"),
            })
        return results

    def _cmd_history(self, opts: dict, contacts, messages, pipeline) -> dict:
        chat_name = opts["chat_name"]
        limit, offset = opts["limit"], opts["offset"]
        start_time, end_time = opts["start_time"], opts["end_time"]
        msg_type, media = opts["msg_type"], opts["media"]
        try:
            if msg_type is not None and msg_type not in messages.MSG_TYPE_FILTERS:
                raise ValueError(f"无效的消息类型: {msg_type}")
            messages.validate_pagination(limit, offset, limit_max=None)
            start_ts, end_ts = messages.parse_time_range(start_time, end_time)
        except ValueError as e:
            raise pipeline.PipelineError(f"读取微信数据失败：错误: {e}")

        chat_ctx = self._resolve_chat_context(chat_name, contacts, messages)
        if not chat_ctx:
            raise pipeline.PipelineError(f"读取微信数据失败：找不到聊天对象: {chat_name}")
        if not chat_ctx["db_path"]:
            raise pipeline.PipelineError(f"读取微信数据失败：找不到 {chat_ctx['display_name']} 的消息记录")

        names = contacts.get_contact_names(self._cache, self._decrypted_dir)
        type_filter = messages.MSG_TYPE_FILTERS[msg_type] if msg_type else None
        lines, failures = messages.collect_chat_history(
            chat_ctx, names, self._display_name_fn(contacts),
            start_ts=start_ts, end_ts=end_ts, limit=limit, offset=offset,
            msg_type_filter=type_filter, resolve_media=media, db_dir=self._db_dir,
        )
        return {
            "chat": chat_ctx["display_name"],
            "username": chat_ctx["username"],
            "is_group": chat_ctx["is_group"],
            "count": len(lines),
            "offset": offset,
            "limit": limit,
            "start_time": start_time or None,
            "end_time": end_time or None,
            "type": msg_type or None,
            "messages": lines,
            "failures": failures if failures else None,
        }

    def _cmd_search(self, opts: dict, contacts, messages, pipeline) -> dict:
        keyword = opts["keyword"]
        chat_names = opts["chats"]
        limit, offset = opts["limit"], opts["offset"]
        start_time, end_time = opts["start_time"], opts["end_time"]
        msg_type = opts["msg_type"]
        try:
            if msg_type is not None and msg_type not in messages.MSG_TYPE_FILTERS:
                raise ValueError(f"无效的消息类型: {msg_type}")
            messages.validate_pagination(limit, offset)
            start_ts, end_ts = messages.parse_time_range(start_time, end_time)
        except ValueError as e:
            raise pipeline.PipelineError(f"读取微信数据失败：错误: {e}")

        names = contacts.get_contact_names(self._cache, self._decrypted_dir)
        candidate_limit = messages._candidate_page_size(limit, offset)
        type_filter = messages.MSG_TYPE_FILTERS[msg_type] if msg_type else None
        disp_fn = self._display_name_fn(contacts)

        if len(chat_names) == 1:
            chat_ctx = self._resolve_chat_context(chat_names[0], contacts, messages)
            if not chat_ctx:
                raise pipeline.PipelineError(f"读取微信数据失败：找不到聊天对象: {chat_names[0]}")
            if not chat_ctx["db_path"]:
                raise pipeline.PipelineError(f"读取微信数据失败：找不到 {chat_ctx['display_name']} 的消息记录")
            entries, failures = messages.collect_chat_search(
                chat_ctx, names, keyword, disp_fn,
                start_ts=start_ts, end_ts=end_ts, candidate_limit=candidate_limit,
                msg_type_filter=type_filter,
            )
            scope = chat_ctx["display_name"]
        elif len(chat_names) > 1:
            resolved, unresolved, seen = [], [], set()
            for cname in chat_names:
                nm = (cname or "").strip()
                if not nm:
                    unresolved.append("(空)")
                    continue
                rc = self._resolve_chat_context(nm, contacts, messages)
                if not rc:
                    unresolved.append(nm)
                    continue
                if not rc["message_tables"] or rc["username"] in seen:
                    continue
                seen.add(rc["username"])
                resolved.append(rc)
            if not resolved:
                raise pipeline.PipelineError("读取微信数据失败：错误: 没有可查询的聊天对象")
            entries, failures = [], []
            for rc in resolved:
                e, f = messages.collect_chat_search(
                    rc, names, keyword, disp_fn,
                    start_ts=start_ts, end_ts=end_ts, candidate_limit=candidate_limit,
                    msg_type_filter=type_filter,
                )
                entries.extend(e)
                failures.extend(f)
            if unresolved:
                failures.append("未找到: " + "、".join(unresolved))
            scope = f"{len(resolved)} 个聊天对象"
        else:
            entries, failures = messages.search_all_messages(
                self._msg_db_keys, self._cache, names, keyword, disp_fn,
                start_ts=start_ts, end_ts=end_ts, candidate_limit=candidate_limit,
                msg_type_filter=type_filter,
            )
            scope = "全部消息"

        paged = messages._page_ranked_entries(entries, limit, offset)
        return {
            "scope": scope,
            "keyword": keyword,
            "count": len(paged),
            "offset": offset,
            "limit": limit,
            "start_time": start_time or None,
            "end_time": end_time or None,
            "type": msg_type or None,
            "results": [item[1] for item in paged],
            "failures": failures if failures else None,
        }

    def voice_wav(self, server_id: str) -> bytes:
        import wechat_media
        if not wechat_media.VOICE_ID.fullmatch(server_id or ""):
            raise wechat_media.MediaError("语音取不到")
        with self._lock:
            try:
                self._refresh()
            except Exception:
                raise wechat_media.MediaError("这条语音本机没有或转不出来")
            media_keys = sorted(
                k for k in self._all_keys if re.fullmatch(r"message/media_\d+\.db", k.replace("\\", "/"))
            )
            svr = int(server_id)
            for rel in media_keys:
                path = self._cache.get(rel)
                if not path:
                    continue
                try:
                    with closing(sqlite3.connect(path)) as conn:
                        row = conn.execute("SELECT voice_data FROM VoiceInfo WHERE svr_id = ?", (svr,)).fetchone()
                except sqlite3.Error:
                    continue
                if row and row[0]:
                    try:
                        wav = wechat_media.silk_to_wav(bytes(row[0]))
                    except ImportError:
                        raise wechat_media.MediaError("没装语音解码库，在项目目录运行 ./install.sh")
                    except Exception:
                        raise wechat_media.MediaError("这条语音本机没有或转不出来")
                    if not wav.startswith(b"RIFF"):
                        raise wechat_media.MediaError("这条语音本机没有或转不出来")
                    return wav
        raise wechat_media.MediaError("这条语音本机没有或转不出来")

    def db_path(self, rel_key: str) -> str | None:
        """某个微信库（相对 db_storage，如 contact/contact.db）解开后的本机路径；没有密钥、库不在、解不开都是 None。
        源库变了才重解（FastDBCache.get）；拿的是读库的锁，别放进每 2 秒一次的状态里。"""
        with self._lock:
            try:
                self._refresh()
                return self._cache.get(rel_key) or None
            except Exception:
                return None

    def self_username(self) -> str:
        """本机登录的微信号（上游 get_self_username，认不出是空串）。联系人库变了才重认（_refresh 在那时清上游的缓存）。"""
        with self._lock:
            try:
                contacts, _ = self._refresh()
                return contacts.get_self_username(self._db_dir, self._cache, self._decrypted_dir) or ""
            except Exception:
                return ""


_READER = WeChatInProcessReader()


def get_reader() -> WeChatInProcessReader:
    return _READER


def _parse_cli_args(args: tuple[str, ...]) -> tuple[str, dict] | None:
    """只解析 sessions / history / search 的标准参数；遇到未知选项返回 None 回退子进程。"""
    if not args:
        return None
    cmd = args[0]
    i = 1
    if cmd == "sessions":
        limit = 20
        while i < len(args):
            a = args[i]
            if a == "--limit" and i + 1 < len(args):
                try:
                    limit = int(args[i + 1])
                except ValueError:
                    return None
                i += 2
            elif a == "--format" and i + 1 < len(args):
                if args[i + 1] != "json":
                    return None
                i += 2
            else:
                return None
        return "sessions", {"limit": limit}

    if cmd == "history":
        pos = []
        opts = {"limit": 50, "offset": 0, "start_time": "", "end_time": "", "msg_type": None, "media": False}
        while i < len(args):
            a = args[i]
            if a in ("--limit", "--offset") and i + 1 < len(args):
                try:
                    opts[a[2:]] = int(args[i + 1])
                except ValueError:
                    return None
                i += 2
            elif a in ("--start-time", "--end-time") and i + 1 < len(args):
                opts[a[2:].replace("-", "_")] = args[i + 1]
                i += 2
            elif a == "--type" and i + 1 < len(args):
                opts["msg_type"] = args[i + 1]
                i += 2
            elif a == "--media":
                opts["media"] = True
                i += 1
            elif a == "--format" and i + 1 < len(args):
                if args[i + 1] != "json":
                    return None
                i += 2
            elif a.startswith("-"):
                return None
            else:
                pos.append(a)
                i += 1
        if len(pos) != 1:
            return None
        opts["chat_name"] = pos[0]
        return "history", opts

    if cmd == "search":
        pos = []
        opts = {"chats": [], "limit": 20, "offset": 0, "start_time": "", "end_time": "", "msg_type": None}
        while i < len(args):
            a = args[i]
            if a in ("--limit", "--offset") and i + 1 < len(args):
                try:
                    opts[a[2:]] = int(args[i + 1])
                except ValueError:
                    return None
                i += 2
            elif a in ("--start-time", "--end-time") and i + 1 < len(args):
                opts[a[2:].replace("-", "_")] = args[i + 1]
                i += 2
            elif a == "--type" and i + 1 < len(args):
                opts["msg_type"] = args[i + 1]
                i += 2
            elif a == "--chat" and i + 1 < len(args):
                opts["chats"].append(args[i + 1])
                i += 2
            elif a == "--format" and i + 1 < len(args):
                if args[i + 1] != "json":
                    return None
                i += 2
            elif a.startswith("-"):
                return None
            else:
                pos.append(a)
                i += 1
        if len(pos) != 1:
            return None
        opts["keyword"] = pos[0]
        return "search", opts

    return None
