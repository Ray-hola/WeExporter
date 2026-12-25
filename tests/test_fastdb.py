"""FastDBCache 与常驻进程内读取引擎单测 + 基准测速：
整库解密对拍上游、0700/0600 权限、0 I/O 命中、单帧/多帧/覆写页 WAL 增量补丁、跨实例持久化、
WAL 换代（含未截断复用槽位）/ 截断收缩 / 删除回退 base.db 零拷贝克隆、进程内查询与子进程开关守卫、以及增量测速对比；找出磁盘上有、密钥里没有的消息库（unkeyed_msg_dbs）。

用法：.venv/bin/python tests/test_fastdb.py
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from checks import check, tmpdir, summary

import wechat_fastdb as fdb
import wechat_pipeline as pipeline

ENC_KEY = bytes(range(1, 33))  # 32 字节 AES-256 密钥
ENC_HEX = ENC_KEY.hex()
SALT_16 = b"0123456789abcdef"


def encrypt_page(enc_key: bytes, plain_page: bytes, pgno: int, iv_seed: int = 0) -> bytes:
    """把一个明文 4096B SQLite 页按 SQLCipher 4 格式加密成 4096B 页。"""
    assert len(plain_page) == fdb.PAGE_SZ
    iv = hashlib.md5(f"{pgno}:{iv_seed}".encode()).digest()
    lib = fdb._init_lib()
    if lib:
        moved = ctypes.c_size_t()
        if pgno == 1:
            body = plain_page[fdb.SALT_SZ:fdb.ENC_END]
            out = ctypes.create_string_buffer(len(body))
            rc = lib.CCCrypt(0, 0, 0, enc_key, len(enc_key), iv, body, len(body), out, len(body), ctypes.byref(moved))
            assert rc == 0
            return SALT_16 + out.raw + iv + b"\xaa" * 64
        body = plain_page[:fdb.ENC_END]
        out = ctypes.create_string_buffer(len(body))
        rc = lib.CCCrypt(0, 0, 0, enc_key, len(enc_key), iv, body, len(body), out, len(body), ctypes.byref(moved))
        assert rc == 0
        return out.raw + iv + b"\xbb" * 64
    from Crypto.Cipher import AES
    if pgno == 1:
        enc = AES.new(enc_key, AES.MODE_CBC, iv).encrypt(plain_page[fdb.SALT_SZ:fdb.ENC_END])
        return SALT_16 + enc + iv + b"\xaa" * 64
    enc = AES.new(enc_key, AES.MODE_CBC, iv).encrypt(plain_page[:fdb.ENC_END])
    return enc + iv + b"\xbb" * 64


def encrypt_sqlite_file(plain_db: Path, enc_db: Path, enc_key: bytes = ENC_KEY) -> int:
    raw = plain_db.read_bytes()
    assert len(raw) % fdb.PAGE_SZ == 0
    pages = len(raw) // fdb.PAGE_SZ
    enc_db.parent.mkdir(parents=True, exist_ok=True)
    with open(enc_db, "wb") as f:
        for pgno in range(1, pages + 1):
            off = (pgno - 1) * fdb.PAGE_SZ
            f.write(encrypt_page(enc_key, raw[off:off + fdb.PAGE_SZ], pgno))
    return pages


def wal_header(salt1: int, salt2: int, page_size: int = fdb.PAGE_SZ) -> bytes:
    # 32 字节标准 WAL 头：magic, format, page_size, ckpt_seq, salt1, salt2, cksum1, cksum2
    return struct.pack(">IIIIIIII", 0x377F0682, 3007000, page_size, 1, salt1, salt2, 0, 0)


def wal_frame(pgno: int, plain_page: bytes, salt1: int, salt2: int, db_pages: int = 0, seed: int = 0) -> bytes:
    fh = struct.pack(">IIIIII", pgno, db_pages, salt1, salt2, 0, 0)
    return fh + encrypt_page(ENC_KEY, plain_page, pgno, iv_seed=seed)


def diff_pages(old_bytes: bytes, new_bytes: bytes) -> list[tuple[int, bytes]]:
    """比较两个明文 SQLite 库字节，返回所有变化或新增的 (pgno, 4096B 明文页)。"""
    assert len(new_bytes) % fdb.PAGE_SZ == 0
    new_n = len(new_bytes) // fdb.PAGE_SZ
    changed = []
    for pgno in range(1, new_n + 1):
        off = (pgno - 1) * fdb.PAGE_SZ
        new_p = new_bytes[off:off + fdb.PAGE_SZ]
        old_p = old_bytes[off:off + fdb.PAGE_SZ] if off + fdb.PAGE_SZ <= len(old_bytes) else None
        if new_p != old_p:
            changed.append((pgno, new_p))
    return changed


def init_reserved_sqlite(db_path: Path) -> None:
    """初始化与 SQLCipher 4 一致的页尾预留 80 字节（reserved_space=80, page_size=4096）明文 SQLite 库，
    确保 SQLite 不把任何 B-tree 单元分配在每页最后 80 字节的 IV+HMAC 区。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA page_size = 4096")
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("CREATE TABLE _seed (x INTEGER)")
        conn.execute("DROP TABLE _seed")
    raw = bytearray(db_path.read_bytes())
    raw[20] = fdb.RESERVE_SZ  # offset 20: reserved bytes per page (80)
    db_path.write_bytes(bytes(raw))
    with sqlite3.connect(db_path) as conn:
        conn.execute("VACUUM")


def query_items(db_path: str | Path) -> list[tuple[int, str]]:
    with sqlite3.connect(db_path) as conn:
        return conn.execute("SELECT id, val FROM items ORDER BY id").fetchall()


# ---------- 1. 整库解密 + 权限 + 对拍上游 full_decrypt ----------
work = tmpdir()
plain = work / "plain.db"
init_reserved_sqlite(plain)
with sqlite3.connect(plain) as conn:
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, val TEXT NOT NULL)")
    conn.executemany("INSERT INTO items (id, val) VALUES (?, ?)", [(i, f"base-{i}-" + "x" * 120) for i in range(1, 81)])

base_snap = plain.read_bytes()
db_dir = work / "db_storage"
enc_db = db_dir / "message" / "message_0.db"
n_pages = encrypt_sqlite_file(plain, enc_db)
check("测试明文库包含多页（>= 3 页）", n_pages >= 3, n_pages)

all_keys = {"message/message_0.db": {"enc_key": ENC_HEX}}
cdir = work / "cache"
cache = fdb.FastDBCache(all_keys, str(db_dir), cache_dir=cdir)
out_path = cache.get("message/message_0.db")

check("首次 get 解密成功并能按 SQLite 查询全部 80 行",
      out_path is not None and len(query_items(out_path)) == 80 and query_items(out_path)[0][1].startswith("base-1-"),
      out_path)
check("缓存目录权限 0700，base.db / work.db / _meta.json 权限均为 0600",
      oct(cdir.stat().st_mode & 0o777) == "0o700"
      and all(oct(p.stat().st_mode & 0o777) == "0o600" for p in cdir.iterdir() if p.is_file()),
      [(p.name, oct(p.stat().st_mode & 0o777)) for p in cdir.iterdir()])
check("首次 get 统计：full_decrypts=1, clones=1, hits=0, wal_deltas=0",
      cache.stats == {"hits": 0, "wal_deltas": 0, "wal_frames": 0, "clones": 1, "full_decrypts": 1}, cache.stats)

core = fdb.load_upstream_core()
if core is not None:
    saved_sys = list(sys.path)
    try:
        proj_root = Path(__file__).resolve().parent.parent
        sys.path[:] = [p for p in sys.path if Path(p or os.getcwd()).resolve() != proj_root]
        from wechat_cli.core.crypto import full_decrypt as upstream_full_decrypt
    finally:
        sys.path[:] = saved_sys
    up_out = work / "upstream.db"
    upstream_full_decrypt(str(enc_db), str(up_out), ENC_KEY)
    check("FastDBCache 整库解密结果与上游 crypto.full_decrypt 逐字节 100% 一致",
          Path(out_path).read_bytes() == up_out.read_bytes(), (len(Path(out_path).read_bytes()), len(up_out.read_bytes())))

# 重复读取：0 I/O 命中
out_again = cache.get("message/message_0.db")
check("主库与 WAL 未变时 0 I/O 直接命中",
      out_again == out_path and cache.stats["hits"] == 1 and cache.stats["full_decrypts"] == 1 and cache.stats["clones"] == 1,
      cache.stats)

# ---------- 2. 增量 WAL 帧追加（单帧、多帧、同页覆写 + 页 1 更新） ----------
wal_path = Path(str(enc_db) + "-wal")
S1, S2 = 0x11223344, 0x55667788

# 构造一次单页修改（只改最后一行文本，不动库页数和页 1 schema_cookie，验证单帧追加）
stage1 = work / "stage1.db"
shutil.copyfile(plain, stage1)
with sqlite3.connect(stage1) as conn:
    conn.execute("UPDATE items SET val = ? WHERE id = 80", ("updated-single-frame-" + "y" * 100,))
snap1 = stage1.read_bytes()
delta1 = [(pg, data) for pg, data in diff_pages(base_snap, snap1) if pg != 1] or diff_pages(base_snap, snap1)
# 若 SQLite 连同页 1 的 change counter 一起改了，验证单帧时只放数据叶子页即可让查询读出新值
leaf_pgno, leaf_page = delta1[-1]
wal_path.write_bytes(wal_header(S1, S2) + wal_frame(leaf_pgno, leaf_page, S1, S2, len(snap1) // fdb.PAGE_SZ, seed=1))

out1 = cache.get("message/message_0.db")
rows1 = dict(query_items(out1))
check("单帧 WAL 增量：不重解主库、不重克隆 base.db，只补丁 1 帧，新值立即可读",
      rows1[80].startswith("updated-single-frame-")
      and cache.stats["full_decrypts"] == 1
      and cache.stats["clones"] == 1
      and cache.stats["wal_deltas"] == 1
      and cache.stats["wal_frames"] == 1,
      (rows1.get(80), cache.stats))

# 多帧追加（插入多批新数据，可能扩页并连带页 1 更新）
stage2 = work / "stage2.db"
shutil.copyfile(stage1, stage2)
with sqlite3.connect(stage2) as conn:
    conn.executemany("INSERT INTO items (id, val) VALUES (?, ?)", [(i, f"appended-{i}-" + "z" * 200) for i in range(81, 141)])
snap2 = stage2.read_bytes()
delta2 = diff_pages(snap1, snap2)
check("第二批写入产生了多个脏页（>= 2 帧）", len(delta2) >= 2, len(delta2))
with open(wal_path, "ab") as wf:
    for pgno, pdata in delta2:
        wf.write(wal_frame(pgno, pdata, S1, S2, len(snap2) // fdb.PAGE_SZ, seed=2))

prev_frames = cache.stats["wal_frames"]
out2 = cache.get("message/message_0.db")
rows2 = dict(query_items(out2))
check("多帧 WAL 追加：仅从上次偏移增量解密新增帧（full_decrypts=1, clones=1），140 行全部可读",
      len(rows2) == 140
      and rows2[140].startswith("appended-140-")
      and cache.stats["full_decrypts"] == 1
      and cache.stats["clones"] == 1
      and cache.stats["wal_deltas"] == 2
      and cache.stats["wal_frames"] == prev_frames + len(delta2),
      (len(rows2), cache.stats))

# 页覆写（再次修改已经出现在 WAL 里的同一数据页 + 页 1）
stage3 = work / "stage3.db"
shutil.copyfile(stage2, stage3)
with sqlite3.connect(stage3) as conn:
    conn.execute("UPDATE items SET val = 'overwritten-80' WHERE id = 80")
    conn.execute("UPDATE items SET val = 'overwritten-140' WHERE id = 140")
snap3 = stage3.read_bytes()
delta3 = diff_pages(snap2, snap3)
with open(wal_path, "ab") as wf:
    for pgno, pdata in delta3:
        wf.write(wal_frame(pgno, pdata, S1, S2, len(snap3) // fdb.PAGE_SZ, seed=3))

prev_frames = cache.stats["wal_frames"]
out3 = cache.get("message/message_0.db")
rows3 = dict(query_items(out3))
check("WAL 同页覆写：后追加的帧准确覆盖先前补丁页，不重解主库",
      rows3[80] == "overwritten-80" and rows3[140] == "overwritten-140"
      and cache.stats["full_decrypts"] == 1 and cache.stats["clones"] == 1
      and cache.stats["wal_frames"] == prev_frames + len(delta3),
      (rows3.get(80), rows3.get(140), cache.stats))

# 跨进程/跨实例持久化复用 _meta.json
cache2 = fdb.FastDBCache(all_keys, str(db_dir), cache_dir=cdir)
out_persist = cache2.get("message/message_0.db")
check("新建 FastDBCache 实例复用磁盘 _meta.json：0 次 full_decrypt、0 次 wal_delta 直接命中",
      out_persist == out3 and cache2.stats["hits"] == 1 and cache2.stats["full_decrypts"] == 0 and cache2.stats["wal_deltas"] == 0,
      cache2.stats)

# 新实例上继续追加 1 帧
stage4 = work / "stage4.db"
shutil.copyfile(stage3, stage4)
with sqlite3.connect(stage4) as conn:
    conn.execute("UPDATE items SET val = 'cross-instance-1' WHERE id = 1")
snap4 = stage4.read_bytes()
delta4 = [(pg, p) for pg, p in diff_pages(snap3, snap4) if pg != 1] or diff_pages(snap3, snap4)
with open(wal_path, "ab") as wf:
    wf.write(wal_frame(delta4[0][0], delta4[0][1], S1, S2, len(snap4) // fdb.PAGE_SZ, seed=4))
out4 = cache2.get("message/message_0.db")
check("新建实例继续追加 1 帧 WAL：只解新增的 1 帧，0 次 full_decrypt",
      dict(query_items(out4))[1] == "cross-instance-1"
      and cache2.stats["full_decrypts"] == 0 and cache2.stats["clones"] == 0 and cache2.stats["wal_frames"] == 1,
      cache2.stats)

# ---------- 3. WAL 换代（salt 变化 + 未截断旧帧残留复用）、收缩与删除 ----------
S1_NEW, S2_NEW = 0x99AABBCC, 0xDDEEFF00
stage_gen2 = work / "stage_gen2.db"
shutil.copyfile(plain, stage_gen2)
with sqlite3.connect(stage_gen2) as conn:
    conn.execute("UPDATE items SET val = 'gen2-only' WHERE id = 2")
snap_gen2 = stage_gen2.read_bytes()
delta_gen2 = diff_pages(base_snap, snap_gen2)

# 模拟 SQLite checkpoint 后不截断 -wal 文件：前面写新 salt 的帧，后面残留旧 salt 的帧（总文件大小比新帧更大）
old_wal_bytes = wal_path.read_bytes()
new_prefix = wal_header(S1_NEW, S2_NEW) + b"".join(
    wal_frame(pg, p, S1_NEW, S2_NEW, len(snap_gen2) // fdb.PAGE_SZ, seed=10) for pg, p in delta_gen2
)
assert len(old_wal_bytes) > len(new_prefix)
recycled_wal = bytearray(old_wal_bytes)
recycled_wal[:len(new_prefix)] = new_prefix
wal_path.write_bytes(bytes(recycled_wal))

clones_before = cache.stats["clones"]
out_gen2 = cache.get("message/message_0.db")
rows_gen2 = dict(query_items(out_gen2))
check("WAL salt 换代（含未截断旧帧残留）：零拷贝克隆 base.db 重放新代帧，旧代第 81..140 行全部清退，full_decrypts 仍为 1",
      len(rows_gen2) == 80 and rows_gen2[2] == "gen2-only" and rows_gen2[80].startswith("base-80-")
      and cache.stats["full_decrypts"] == 1 and cache.stats["clones"] == clones_before + 1,
      (len(rows_gen2), rows_gen2.get(2), cache.stats))

# 在未截断的复用 -wal 中继续覆写下一个旧槽位（文件总长度不变！）
stage_gen2b = work / "stage_gen2b.db"
shutil.copyfile(stage_gen2, stage_gen2b)
with sqlite3.connect(stage_gen2b) as conn:
    conn.execute("UPDATE items SET val = 'gen2-slot-overwrite' WHERE id = 3")
snap_gen2b = stage_gen2b.read_bytes()
delta_gen2b = [(pg, p) for pg, p in diff_pages(snap_gen2, snap_gen2b) if pg != 1] or diff_pages(snap_gen2, snap_gen2b)
extra_frame = wal_frame(delta_gen2b[0][0], delta_gen2b[0][1], S1_NEW, S2_NEW, len(snap_gen2b) // fdb.PAGE_SZ, seed=11)
assert len(new_prefix) + len(extra_frame) <= len(recycled_wal)
recycled_wal[len(new_prefix):len(new_prefix) + len(extra_frame)] = extra_frame
wal_path.write_bytes(bytes(recycled_wal))

clones_before = cache.stats["clones"]
out_gen2b = cache.get("message/message_0.db")
check("复用未截断 -wal 覆写下一槽位（文件长度未增）：增量识别新帧并补丁，不重克隆、不重解主库",
      dict(query_items(out_gen2b))[3] == "gen2-slot-overwrite"
      and cache.stats["full_decrypts"] == 1 and cache.stats["clones"] == clones_before,
      (dict(query_items(out_gen2b)).get(3), cache.stats))

# WAL 截断为空 / 删除：回退干净 base.db
wal_path.unlink()
clones_before = cache.stats["clones"]
out_clean = cache.get("message/message_0.db")
rows_clean = dict(query_items(out_clean))
check("WAL 删除后：零拷贝克隆回退到干净 base.db，full_decrypts 仍为 1",
      len(rows_clean) == 80 and rows_clean[2].startswith("base-2-") and rows_clean[3].startswith("base-3-")
      and cache.stats["full_decrypts"] == 1 and cache.stats["clones"] == clones_before + 1,
      cache.stats)

# ---------- 4. can_run_inprocess 守卫 + 常驻进程内读取器端到端测试 ----------
stub_script = work / "stub-cli"
stub_script.write_text("#!/bin/sh\nexit 0\n")
stub_script.chmod(0o755)
fake_venv = work / "fake_venv"
(fake_venv / "bin").mkdir(parents=True)
(fake_venv / "pyvenv.cfg").write_text("")
(fake_venv / "bin" / "wechat-cli").write_text("")
(fake_venv / "bin" / "python").write_text("#!/bin/sh\nexit 0\n")
(fake_venv / "bin" / "python").chmod(0o755)

check("stub 脚本绝不走进程内模式", pipeline.can_run_inprocess(str(stub_script)) is False)
check("假 .venv 脚本绝不走进程内模式", pipeline.can_run_inprocess(str(fake_venv / "bin" / "wechat-cli")) is False)

real_venv_cli = Path(__file__).resolve().parent.parent / ".venv" / "bin" / "wechat-cli"
if core is not None and real_venv_cli.is_file() and os.path.samefile(real_venv_cli.with_name("python"), sys.executable):
    check("真实 .venv Python 下 can_run_inprocess 为 True", pipeline.can_run_inprocess(str(real_venv_cli)) is True)
    os.environ["WECHAT_CLI_SUBPROCESS"] = "1"
    try:
        check("WECHAT_CLI_SUBPROCESS=1 强制关闭进程内模式", pipeline.can_run_inprocess(str(real_venv_cli)) is False)
    finally:
        os.environ.pop("WECHAT_CLI_SUBPROCESS", None)

    # 造一套最小加密微信库（session.db、contact.db、message_0.db），端到端验证进程内查询与增量 WAL 实时可见
    e2e = tmpdir()
    e2e_db = e2e / "acct" / "db_storage"
    (e2e / "acct" / "msg").mkdir(parents=True)

    p_contact = e2e / "plain_contact.db"
    init_reserved_sqlite(p_contact)
    with sqlite3.connect(p_contact) as conn:
        conn.execute("CREATE TABLE contact (id INTEGER PRIMARY KEY, username TEXT, nick_name TEXT, remark TEXT)")
        conn.execute("INSERT INTO contact VALUES (1, 'g1@chatroom', '测试群', '')")
        conn.execute("INSERT INTO contact VALUES (2, 'u_alice', '小艾', '艾丽斯')")
    encrypt_sqlite_file(p_contact, e2e_db / "contact" / "contact.db")

    p_sess = e2e / "plain_session.db"
    init_reserved_sqlite(p_sess)
    with sqlite3.connect(p_sess) as conn:
        conn.execute(
            "CREATE TABLE SessionTable (username TEXT, unread_count INTEGER, summary TEXT, "
            "last_timestamp INTEGER, last_msg_type INTEGER, last_msg_sender TEXT, last_sender_display_name TEXT)"
        )
        conn.execute("INSERT INTO SessionTable VALUES ('g1@chatroom', 1, 'u_alice:\n第一条消息', 1765000100, 1, 'u_alice', '小艾')")
    encrypt_sqlite_file(p_sess, e2e_db / "session" / "session.db")

    tbl = "Msg_" + hashlib.md5(b"g1@chatroom").hexdigest()
    p_msg = e2e / "plain_msg0.db"
    init_reserved_sqlite(p_msg)
    with sqlite3.connect(p_msg) as conn:
        conn.execute("CREATE TABLE Name2Id (user_name TEXT)")
        conn.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (1, 'g1@chatroom')")
        conn.execute("INSERT INTO Name2Id (rowid, user_name) VALUES (2, 'u_alice')")
        conn.execute(
            f"CREATE TABLE [{tbl}] (local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
            "create_time INTEGER, real_sender_id INTEGER, message_content TEXT, WCDB_CT_message_content INTEGER, packed_info_data BLOB)"
        )
        conn.execute(f"INSERT INTO [{tbl}] VALUES (1, 9001, 1, 1765000100, 2, 'u_alice:\n第一条消息', 0, NULL)")
    msg0_snap = p_msg.read_bytes()
    enc_msg0 = e2e_db / "message" / "message_0.db"
    encrypt_sqlite_file(p_msg, enc_msg0)

    keys_path = e2e / "all_keys.json"
    keys_path.write_text(json.dumps({
        "contact/contact.db": {"enc_key": ENC_HEX},
        "session/session.db": {"enc_key": ENC_HEX},
        "message/message_0.db": {"enc_key": ENC_HEX},
    }))
    cfg_path = e2e / "config.json"
    cfg_path.write_text(json.dumps({
        "db_dir": str(e2e_db),
        "keys_file": str(keys_path),
        "decrypted_dir": str(e2e / "decrypted"),
    }))

    env_json = {**os.environ, "WECHAT_CLI_CONFIG": str(cfg_path), "WECHAT_PLUS_JSON": "1"}
    sessions = pipeline.run_cli(str(real_venv_cli), "sessions", "--limit", "10", env={**os.environ, "WECHAT_CLI_CONFIG": str(cfg_path)})
    check("进程内 sessions 查询返回解密后的会话与联系人备注",
          len(sessions) == 1 and sessions[0]["chat"] == "测试群" and sessions[0]["sender"] == "艾丽斯", sessions)

    hist1 = pipeline.run_cli(str(real_venv_cli), "history", "g1@chatroom", "--limit", "10", env=env_json)
    check("进程内 history (WECHAT_PLUS_JSON=1) 返回完整结构化记录（含 8 列直取的 server_id）",
          hist1["count"] == 1 and hist1["messages"][0]["server_id"] == "9001"
          and hist1["messages"][0]["sender"] == {"id": "u_alice", "name": "艾丽斯"}
          and hist1["messages"][0]["text"] == "第一条消息",
          hist1)

    # 往 message_0.db-wal 追加一条新消息帧，验证常驻进程内读取器立即感知增量 WAL
    p_msg2 = e2e / "plain_msg0_v2.db"
    shutil.copyfile(p_msg, p_msg2)
    with sqlite3.connect(p_msg2) as conn:
        conn.execute(f"INSERT INTO [{tbl}] VALUES (2, 9002, 1, 1765000200, 2, 'u_alice:\nWAL 增量新消息', 0, NULL)")
    msg0_delta = diff_pages(msg0_snap, p_msg2.read_bytes())
    Path(str(enc_msg0) + "-wal").write_bytes(
        wal_header(0xABCD1234, 0x5678EF90)
        + b"".join(wal_frame(pg, p, 0xABCD1234, 0x5678EF90, len(p_msg2.read_bytes()) // fdb.PAGE_SZ, seed=99) for pg, p in msg0_delta)
    )
    hist2 = pipeline.run_cli(str(real_venv_cli), "history", "g1@chatroom", "--limit", "10", env=env_json)
    check("进程内读取器实时读取 -wal 增量新消息",
          hist2["count"] == 2 and [m["text"] for m in hist2["messages"]] == ["第一条消息", "WAL 增量新消息"]
          and hist2["messages"][1]["server_id"] == "9002",
          hist2)

    srch = pipeline.run_cli(str(real_venv_cli), "search", "增量新消息", "--chat", "g1@chatroom", "--limit", "10",
                            env={**os.environ, "WECHAT_CLI_CONFIG": str(cfg_path)})
    check("进程内 search 命中 WAL 增量新消息", srch["count"] == 1 and "WAL 增量新消息" in srch["results"][0], srch)

    # 联系人页用的两个口子：解开后的库路径（db_path）、本机登录的微信号（self_username）；账号目录名 wxid_me_1a2b → 微信号 wxid_me
    import wechat_contacts
    from wechat_fixtures import make_contact_db, make_head_db, JPEG, LISTED_IDS
    e3 = tmpdir()
    e3_db = e3 / "wxid_me_1a2b" / "db_storage"
    plain_c, plain_h = e3 / "plain_contact.db", e3 / "plain_head.db"
    make_contact_db(plain_c)
    make_head_db(plain_h)
    for plain, rel in ((plain_c, "contact/contact.db"), (plain_h, "head_image/head_image.db")):
        raw = bytearray(plain.read_bytes())
        raw[20] = fdb.RESERVE_SZ  # 页尾预留 80 字节（同 init_reserved_sqlite）：先改头、再 VACUUM 重排，加密才对得上
        plain.write_bytes(bytes(raw))
        with sqlite3.connect(plain) as conn:
            conn.execute("VACUUM")
        encrypt_sqlite_file(plain, e3_db / rel)
    (e3 / "keys.json").write_text(json.dumps({"contact/contact.db": {"enc_key": ENC_HEX}, "head_image/head_image.db": {"enc_key": ENC_HEX}}))
    (e3 / "config.json").write_text(json.dumps({"db_dir": str(e3_db), "keys_file": str(e3 / "keys.json"), "decrypted_dir": str(e3 / "decrypted")}))
    saved_cfg = os.environ.get("WECHAT_CLI_CONFIG")
    try:
        os.environ["WECHAT_CLI_CONFIG"] = str(e3 / "config.json")
        cli = str(real_venv_cli)
        got_contact, got_head = pipeline.wechat_db(cli, "contact/contact.db"), pipeline.wechat_db(cli, "head_image/head_image.db")
        check("进程内：wechat_db 给出解开后的库，联系人和头像都读得出",
              bool(got_contact) and bool(got_head) and len(wechat_contacts.load(got_contact)) == len(LISTED_IDS)
              and wechat_contacts.avatar(got_head, "wxid_a") == (JPEG, "image/jpeg"), (got_contact, got_head))
        check("进程内：自己的微信号取自账号目录名", pipeline.self_username(cli) == "wxid_me", pipeline.self_username(cli))
        check("进程内：库不在密钥里是 None", pipeline.wechat_db(cli, "nope/nope.db") is None, None)
        os.environ["WECHAT_CLI_CONFIG"] = str(e3 / "no-such-config.json")
        check("进程内：配置读不到，wechat_db 是 None、self_username 是空串，不抛",
              pipeline.wechat_db(cli, "contact/contact.db") is None and pipeline.self_username(cli) == "", None)
    finally:
        if saved_cfg is None:
            os.environ.pop("WECHAT_CLI_CONFIG", None)
        else:
            os.environ["WECHAT_CLI_CONFIG"] = saved_cfg

# ---------- 4b. 磁盘上有、密钥里没有的消息库：微信写满一个分片会新建 message_N.db，它的密钥要重新提取才有 ----------
kroot = tmpdir()
kdb = kroot / "acct" / "db_storage"
(kdb / "message").mkdir(parents=True)
for name in ("message_0.db", "message_1.db", "message_1.db-wal", "biz_message_0.db", "message_fts.db", "message_resource.db"):
    (kdb / "message" / name).write_bytes(b"")
kkeys, kcfg = kroot / "all_keys.json", kroot / "config.json"
kcfg.write_text(json.dumps({"db_dir": str(kdb), "keys_file": str(kkeys)}), encoding="utf-8")
kkeys.write_text(json.dumps({"message/message_0.db": {"enc_key": "x"}, "message\\biz_message_0.db": {"enc_key": "x"},
                             "_meta": {"v": 1}}), encoding="utf-8")
check("没有密钥的消息库：只认 message_N.db / biz_message_N.db，Windows 写法的键也认，-wal、fts、resource 不算",
      fdb.unkeyed_msg_dbs(kcfg) == ["message/message_1.db"], fdb.unkeyed_msg_dbs(kcfg))
kkeys.write_text(json.dumps({"message/message_0.db": {}, "message/message_1.db": {}, "message/biz_message_0.db": {}}), encoding="utf-8")
check("……补提密钥之后就没有了", fdb.unkeyed_msg_dbs(kcfg) == [], fdb.unkeyed_msg_dbs(kcfg))
kcfg.write_text(json.dumps({"db_dir": str(kdb)}), encoding="utf-8")
check("……配置里没写 keys_file：和上游一样用配置旁边的 all_keys.json", fdb.unkeyed_msg_dbs(kcfg) == [], fdb.unkeyed_msg_dbs(kcfg))
kkeys.unlink()
check("……密钥文件读不到：判断不了，不拦（返回空）", fdb.unkeyed_msg_dbs(kcfg) == [], fdb.unkeyed_msg_dbs(kcfg))
check("……配置读不到：不拦", fdb.unkeyed_msg_dbs(kroot / "没有.json") == [], None)

# ---------- 5. 基准测速对比（整库重解 vs FastDBCache WAL 增量，以及子进程 vs 进程内） ----------
bench_dir = tmpdir()
bench_plain = bench_dir / "bench_plain.db"
# 构造 16 MB（4096 页）的加密库做微观基准，换算 512 MB / 1 GB 实库同等比例提速
TARGET_PAGES = 4096
init_reserved_sqlite(bench_plain)
with sqlite3.connect(bench_plain) as conn:
    conn.execute("CREATE TABLE blobs (id INTEGER PRIMARY KEY, pad BLOB)")
    payload = b"M" * 3500
    conn.executemany("INSERT INTO blobs (id, pad) VALUES (?, ?)", [(i, payload) for i in range(1, TARGET_PAGES)])
bench_raw = bench_plain.read_bytes()
if len(bench_raw) < TARGET_PAGES * fdb.PAGE_SZ:
    # 精确凑足 4096 页做对称吞吐基准
    with sqlite3.connect(bench_plain) as conn:
        need = TARGET_PAGES - (len(bench_raw) // fdb.PAGE_SZ)
        base_id = TARGET_PAGES + 10
        conn.executemany("INSERT INTO blobs (id, pad) VALUES (?, ?)", [(base_id + i, payload) for i in range(max(0, need))])
bench_raw = bench_plain.read_bytes()
bench_pages = len(bench_raw) // fdb.PAGE_SZ
bench_enc = bench_dir / "db_storage" / "message" / "message_0.db"
encrypt_sqlite_file(bench_plain, bench_enc)
bench_wal = Path(str(bench_enc) + "-wal")
bench_keys = {"message/message_0.db": {"enc_key": ENC_HEX}}

if core is not None:
    t0 = time.perf_counter()
    upstream_full_decrypt(str(bench_enc), str(bench_dir / "up_bench.db"), ENC_KEY)
    up_full_ms = (time.perf_counter() - t0) * 1000.0
else:
    up_full_ms = 0.0

bcache = fdb.FastDBCache(bench_keys, str(bench_dir / "db_storage"), cache_dir=bench_dir / "fcache")
t0 = time.perf_counter()
bcache.get("message/message_0.db")
fast_full_ms = (time.perf_counter() - t0) * 1000.0

# 写入 1 帧 WAL，测量增量补丁耗时（取 20 次增量追加平均）
bench_wal.write_bytes(wal_header(0x13572468, 0x24681357))
frame_bytes = wal_frame(2, bench_raw[fdb.PAGE_SZ:2 * fdb.PAGE_SZ], 0x13572468, 0x24681357, bench_pages, seed=77)
t0 = time.perf_counter()
with open(bench_wal, "ab") as wf:
    for _ in range(20):
        wf.write(frame_bytes)
        bcache.get("message/message_0.db")
delta_avg_ms = ((time.perf_counter() - t0) * 1000.0) / 20.0

t0 = time.perf_counter()
for _ in range(100):
    bcache.get("message/message_0.db")
hit_avg_ms = ((time.perf_counter() - t0) * 1000.0) / 100.0

if up_full_ms > 0:
    # 真实微信 message_0.db 通常 512 MB（32 倍于 16 MB 样本），上游每次 WAL 变动都要重解整库，FastDBCache 恒为单帧 O(1)
    est_512mb_up_ms = up_full_ms * (131072 / max(1, bench_pages))
    wal_speedup_16mb = up_full_ms / max(delta_avg_ms, 0.001)
    wal_speedup_512mb = est_512mb_up_ms / max(delta_avg_ms, 0.001)
    print(
        f"  [BENCH DB] {bench_pages} pages ({bench_pages * 4 // 1024} MB): "
        f"upstream full_decrypt={up_full_ms:.2f} ms vs FastDB full_decrypt={fast_full_ms:.2f} ms "
        f"({up_full_ms / max(fast_full_ms, 0.01):.1f}x); "
        f"1-frame WAL delta={delta_avg_ms:.3f} ms ({wal_speedup_16mb:,.0f}x on 16MB, ~{wal_speedup_512mb:,.0f}x on 512MB DB); "
        f"0-IO hit={hit_avg_ms:.4f} ms"
    )
    check("FastDBCache 单帧 WAL 增量比整库重解快至少 50 倍（16 MB 样本；512 MB 库等价 >1,500 倍）",
          wal_speedup_16mb >= 50.0, (up_full_ms, delta_avg_ms, wal_speedup_16mb))

if core is not None and real_venv_cli.is_file() and os.path.samefile(real_venv_cli.with_name("python"), sys.executable):
    sub_env = {**os.environ, "WECHAT_CLI_CONFIG": str(cfg_path), "WECHAT_PLUS_JSON": "1", "WECHAT_CLI_SUBPROCESS": "1"}
    inp_env = {**os.environ, "WECHAT_CLI_CONFIG": str(cfg_path), "WECHAT_PLUS_JSON": "1"}
    t0 = time.perf_counter()
    for _ in range(3):
        pipeline.run_cli(str(real_venv_cli), "history", "g1@chatroom", "--limit", "10", env=sub_env)
    sub_ms = ((time.perf_counter() - t0) * 1000.0) / 3.0

    t0 = time.perf_counter()
    for _ in range(50):
        pipeline.run_cli(str(real_venv_cli), "history", "g1@chatroom", "--limit", "10", env=inp_env)
    inp_ms = ((time.perf_counter() - t0) * 1000.0) / 50.0
    cli_speedup = sub_ms / max(inp_ms, 0.001)
    print(f"  [BENCH QUERY] subprocess={sub_ms:.2f} ms vs in-process={inp_ms:.3f} ms ({cli_speedup:,.1f}x speedup)")
    check("常驻进程内查询比每次起 Python 子进程快至少 20 倍", cli_speedup >= 20.0, (sub_ms, inp_ms, cli_speedup))

summary()
