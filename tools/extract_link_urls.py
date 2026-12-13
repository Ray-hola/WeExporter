#!/usr/bin/env python3
"""只读提取某个微信会话里「链接卡片」(appmsg type 5) 的标题和网址。

适用：macOS 上的微信 4.x + wechat-cli 0.2.4 的密钥文件 (~/.wechat-cli/all_keys.json)。
不依赖第三方库：AES-256-CBC 用 macOS 自带 CommonCrypto (ctypes)，zstd 用 Python 3.14+ 标准库。

只读保证：
  * 原始数据库和 -wal 只以 'rb' 打开并复制到临时目录（默认在 ~/ 下新建），
    解密只写临时目录里的副本。
  * 解密后的副本用 sqlite `mode=ro&immutable=1` 打开。
  * 解密副本是全部会话的明文，查完一个库就删；临时目录在结束时整个删除，出错也删。
  * 不打印任何密钥。

用法：
  python3 extract_link_urls.py --chat <会话username> [--hours 24 | --start ... --end ...]
                               [--out-dir DIR] [--format json|text]
"""
import argparse
import ctypes
import datetime as dt
import hashlib
import html
import json
import os
import re
import shutil
import sqlite3
import struct
import sys
import tempfile
import xml.etree.ElementTree as ET

try:
    from compression import zstd as _zstd
except ImportError:  # pragma: no cover
    _zstd = None
try:
    import zstandard as _zstandard
except ImportError:  # pragma: no cover
    _zstandard = None

PAGE_SZ = 4096
RESERVE_SZ = 80  # IV(16) + HMAC(64), SQLCipher 4
SALT_SZ = 16
SQLITE_HDR = b"SQLite format 3\x00"
WAL_HEADER_SZ = 32
WAL_FRAME_HEADER_SZ = 24
ZSTD_MAGIC = bytes([0x28, 0xB5, 0x2F, 0xFD])
MAX_DECODED = 4 * 1024 * 1024

KEYS_PATH = os.path.expanduser("~/.wechat-cli/all_keys.json")
CONFIG_PATH = os.path.expanduser("~/.wechat-cli/config.json")
MSG_DB_RE = re.compile(r"^message/message_(\d+)\.db$")

TAIPEI = dt.timezone(dt.timedelta(hours=8))


# ---------------- AES (CommonCrypto) ----------------
_cc = ctypes.CDLL("/usr/lib/system/libcommonCrypto.dylib")
_cc.CCCrypt.restype = ctypes.c_int
_cc.CCCrypt.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32,
                        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                        ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                        ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]


def aes_cbc_decrypt(key: bytes, iv: bytes, data: bytes) -> bytes:
    out = ctypes.create_string_buffer(len(data) + 16)
    moved = ctypes.c_size_t(0)
    # op=1 decrypt, alg=0 AES, options=0 (no padding)
    st = _cc.CCCrypt(1, 0, 0, key, len(key), iv, data, len(data), out, len(out), ctypes.byref(moved))
    if st != 0:
        raise RuntimeError(f"CCCrypt failed: {st}")
    return out.raw[:moved.value]


def decrypt_page(enc_key: bytes, page: bytes, pgno: int) -> bytes:
    iv = page[PAGE_SZ - RESERVE_SZ: PAGE_SZ - RESERVE_SZ + 16]
    if pgno == 1:
        dec = aes_cbc_decrypt(enc_key, iv, page[SALT_SZ: PAGE_SZ - RESERVE_SZ])
        return SQLITE_HDR + dec + b"\x00" * RESERVE_SZ
    dec = aes_cbc_decrypt(enc_key, iv, page[: PAGE_SZ - RESERVE_SZ])
    return dec + b"\x00" * RESERVE_SZ


def decrypt_db(src_db: str, src_wal: str, dst: str, enc_key: bytes) -> dict:
    """src_* 是临时目录里的副本。解密结果写到 dst（也在临时目录）。"""
    stats = {"pages": 0, "wal_frames_applied": 0, "wal_frames_stale_skipped": 0}
    size = os.path.getsize(src_db)
    with open(src_db, "rb") as fin, open(dst, "wb") as fout:
        for pgno in range(1, size // PAGE_SZ + 1):
            page = fin.read(PAGE_SZ)
            fout.write(decrypt_page(enc_key, page, pgno))
            stats["pages"] += 1
    if src_wal and os.path.exists(src_wal) and os.path.getsize(src_wal) > WAL_HEADER_SZ:
        with open(src_wal, "rb") as wf, open(dst, "r+b") as df:
            hdr = wf.read(WAL_HEADER_SZ)
            ws1, ws2 = struct.unpack(">II", hdr[16:24])
            frame = WAL_FRAME_HEADER_SZ + PAGE_SZ
            while True:
                fh = wf.read(WAL_FRAME_HEADER_SZ)
                if len(fh) < WAL_FRAME_HEADER_SZ:
                    break
                ep = wf.read(PAGE_SZ)
                if len(ep) < PAGE_SZ:
                    break
                pgno = struct.unpack(">I", fh[0:4])[0]
                fs1, fs2 = struct.unpack(">II", fh[8:16])
                if pgno == 0 or pgno > 1_000_000 or fs1 != ws1 or fs2 != ws2:
                    # salt 与 WAL 头不一致 = 上一代 checkpoint 留下的旧帧，SQLite 自己也会忽略
                    stats["wal_frames_stale_skipped"] += 1
                    continue
                df.seek((pgno - 1) * PAGE_SZ)
                df.write(decrypt_page(enc_key, ep, pgno))
                stats["wal_frames_applied"] += 1
    return stats


def zstd_decompress(data: bytes) -> bytes:
    if _zstd is not None:
        return _zstd.decompress(data)
    if _zstandard is not None:
        return _zstandard.ZstdDecompressor().decompress(data, max_output_size=MAX_DECODED)
    raise RuntimeError("no zstd support (need Python >= 3.14 or zstandard)")


def decode_content(value, ct_flag) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    data = bytes(value)
    if data[:4] == ZSTD_MAGIC:
        try:
            return zstd_decompress(data).decode("utf-8", "replace")
        except Exception:
            return ""
    return data.decode("utf-8", "replace")


def split_group_prefix(text: str):
    """群消息正文前面有 'sender_wxid:\\n'。返回 (sender, xml)。"""
    m = re.match(r"^([A-Za-z0-9_\-@.]+):\n(<\?xml|<msg)", text)
    if m:
        return m.group(1), text[m.end(1) + 2:]
    return None, text


def parse_appmsg(xml_text: str):
    start = xml_text.find("<msg")
    if start < 0:
        return None
    try:
        root = ET.fromstring(xml_text[start:].strip())
    except ET.ParseError:
        return None
    return root


def text_of(el, path):
    if el is None:
        return ""
    v = el.findtext(path)
    return (v or "").strip()


def clean_url(u: str) -> str:
    return html.unescape(u or "").strip()


def taipei(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, TAIPEI).strftime("%Y-%m-%d %H:%M:%S")


def scan_chat(plain: str, table: str, where: list, params: list, include_quotes: bool):
    """在一份解密副本里查会话表。返回 (表是否存在, 范围内消息数, 链接卡片列表)。"""
    con = sqlite3.connect(f"file:{plain}?mode=ro&immutable=1", uri=True)
    try:
        exists = con.execute("select 1 from sqlite_master where type='table' and name=?", (table,)).fetchone()
        if not exists:
            return False, 0, []

        names = {}
        try:
            for rid, uname in con.execute("select rowid, user_name from Name2Id"):
                names[rid] = uname
        except sqlite3.Error:
            pass

        sql = (f"select local_id, local_type, real_sender_id, create_time, message_content, "
               f"WCDB_CT_message_content from {table}")
        if where:
            sql += " where " + " and ".join(where)
        sql += " order by create_time, local_id"

        results = []
        total = 0
        for lid, lt, sender_id, ts, mc, ct in con.execute(sql, params):
            total += 1
            base = lt & 0xFFFFFFFF
            sub = lt >> 32
            if base != 49:
                continue
            text = decode_content(mc, ct)
            prefix_sender, xml_text = split_group_prefix(text)
            root = parse_appmsg(xml_text)
            if root is None:
                continue
            appmsg = root.find(".//appmsg")
            if appmsg is None:
                continue
            app_type = text_of(appmsg, "type")
            sender = prefix_sender or names.get(sender_id, "")
            if app_type == "5":
                results.append({
                    "local_id": lid,
                    "time_taipei": taipei(ts),
                    "sender_username": sender,
                    "kind": "link_card",
                    "title": text_of(appmsg, "title"),
                    "des": text_of(appmsg, "des"),
                    "source": text_of(appmsg, "sourcedisplayname"),
                    "url": clean_url(text_of(appmsg, "url")),
                })
            elif app_type == "57" and include_quotes:
                ref = appmsg.find(".//refermsg")
                ref_content = (ref.findtext("content") if ref is not None else "") or ""
                inner = parse_appmsg(ref_content)
                inner_app = inner.find(".//appmsg") if inner is not None else None
                if inner_app is not None and text_of(inner_app, "type") == "5":
                    results.append({
                        "local_id": lid,
                        "time_taipei": taipei(ts),
                        "sender_username": sender,
                        "kind": "quoted_link_card",
                        "reply_text": text_of(appmsg, "title"),
                        "title": text_of(inner_app, "title"),
                        "des": text_of(inner_app, "des"),
                        "source": text_of(inner_app, "sourcedisplayname"),
                        "url": clean_url(text_of(inner_app, "url")),
                    })
        return True, total, results
    finally:
        con.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--chat", required=True, help="会话 username，例如 <会话username>")
    ap.add_argument("--hours", type=float, default=None, help="只看最近 N 小时")
    ap.add_argument("--start", default=None, help="起始时间 YYYY-MM-DD[ HH:MM[:SS]]（本机时区）")
    ap.add_argument("--end", default=None, help="结束时间（本机时区）")
    ap.add_argument("--out-dir", default=None, help="临时目录建在哪里（默认 ~/），结束时删除")
    ap.add_argument("--format", choices=["json", "text"], default="json")
    ap.add_argument("--include-quotes", action="store_true", help="同时解析引用消息里被引用的链接卡片")
    args = ap.parse_args()

    where, params = [], []
    if args.hours is not None:
        where.append("create_time >= ?")
        params.append(int(dt.datetime.now().timestamp() - args.hours * 3600))
    for val, op in ((args.start, ">="), (args.end, "<=")):
        if val:
            t = None
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                try:
                    t = dt.datetime.strptime(val, fmt)
                    break
                except ValueError:
                    pass
            if t is None:
                raise SystemExit(f"bad time: {val}")
            where.append(f"create_time {op} ?")
            params.append(int(t.timestamp()))

    cfg = json.load(open(CONFIG_PATH))
    db_dir = cfg["db_dir"]
    keys = json.load(open(KEYS_PATH))
    # 消息多了微信会分出 message_1.db、message_2.db……，一个会话可能跨几个库
    dbs = sorted((int(m.group(1)), rel) for rel in keys if (m := MSG_DB_RE.match(rel)))
    table = "Msg_" + hashlib.md5(args.chat.encode()).hexdigest()

    parent = args.out_dir or os.path.expanduser("~")
    os.makedirs(parent, mode=0o700, exist_ok=True)
    work = tempfile.mkdtemp(prefix="wechat-linkurl.", dir=parent)
    stats = {"pages": 0, "wal_frames_applied": 0, "wal_frames_stale_skipped": 0}
    found_in, results, total = [], [], 0
    try:
        for _, rel in dbs:
            src_db = os.path.join(db_dir, rel)
            if not os.path.exists(src_db):
                continue
            src_wal = src_db + "-wal"
            copy_db = os.path.join(work, "message.enc.db")
            copy_wal = os.path.join(work, "message.enc.db-wal")
            # 只读复制：源文件只以 rb 打开
            with open(src_db, "rb") as f, open(copy_db, "wb") as g:
                shutil.copyfileobj(f, g)
            if os.path.exists(src_wal):
                with open(src_wal, "rb") as f, open(copy_wal, "wb") as g:
                    shutil.copyfileobj(f, g)
            plain = os.path.join(work, "message.plain.db")
            enc_key = bytes.fromhex(keys[rel]["enc_key"])
            for k, v in decrypt_db(copy_db, copy_wal, plain, enc_key).items():
                stats[k] += v
            del enc_key
            for p in (copy_db, copy_wal):
                if os.path.exists(p):
                    os.remove(p)
            os.chmod(plain, 0o600)
            found, n, items = scan_chat(plain, table, where, params, args.include_quotes)
            os.remove(plain)
            if found:
                found_in.append(rel)
                total += n
                results.extend(items)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    del keys

    if not found_in:
        print(json.dumps({"error": f"table for chat not found: {table}"}, ensure_ascii=False))
        return 2
    results.sort(key=lambda r: r["time_taipei"])

    out = {
        "chat": args.chat,
        "table": table,
        "dbs": found_in,
        "messages_in_range": total,
        "link_cards": len(results),
        "decrypt": stats,
        "items": results,
    }
    if args.format == "json":
        print(json.dumps(out, ensure_ascii=False, indent=1))
    else:
        for r in results:
            print(f"[{r['time_taipei']}] {r['sender_username']} ({r['kind']}) {r['title']}\n    {r['url']}")
        print(f"# messages_in_range={total} link_cards={len(results)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
