#!/usr/bin/env python3
"""把 weflow-cli 的 macOS 扫描结果 (salt -> key) 转成 wechat-cli 0.2.4 的 all_keys.json。

输入（--in）三种形状都认：
  {"ok": true, "keys": {"<salt32hex>": "<key64hex>", ...}, ...}   # macos_dbkey_scan.py --json 的输出
  {"success": true, "keys": {...}}                               # weflow-cli dbkey --scan-macos --json
  {"<salt32hex>": "<key64hex>", ...}                             # 裸 dbKeyMap
输出（--out），wechat-cli 要求的格式（相对 db_storage 的路径 -> {"enc_key": hex}）：
  {"message/message_0.db": {"enc_key": "<key64hex>"}, ...}

做法：遍历 --db-dir 下所有 .db，取第 1 页前 16 字节当 salt，到输入里找同 salt 的密钥。
再按 SQLCipher4 页 1 的 HMAC-SHA512 校验一遍（与 wechat-cli 自带的 verify_enc_key 同一算法）。

安全：任何输出（stdout/stderr）都不含密钥；只打印库名、数量和校验结果。
输出文件权限 0600，原子替换。已有非空且不是 {} 的 --out 默认拒绝覆盖，除非 --force。
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import struct
import sys
import tempfile

PAGE_SZ = 4096
SALT_SZ = 16
KEY_SZ = 32
HEX32 = re.compile(r'^[0-9a-fA-F]{32}$')
HEX64 = re.compile(r'^[0-9a-fA-F]{64}$')


def verify_enc_key(enc_key: bytes, page1: bytes) -> bool:
    salt = page1[:SALT_SZ]
    mac_salt = bytes(b ^ 0x3A for b in salt)
    mac_key = hashlib.pbkdf2_hmac('sha512', enc_key, mac_salt, 2, dklen=KEY_SZ)
    hmac_data = page1[SALT_SZ:PAGE_SZ - 80 + 16]
    stored = page1[PAGE_SZ - 64:PAGE_SZ]
    h = hmac.new(mac_key, hmac_data, hashlib.sha512)
    h.update(struct.pack('<I', 1))
    return hmac.compare_digest(h.digest(), stored)


def load_keymap(path: str) -> dict[str, str]:
    with open(path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    if isinstance(data, dict) and isinstance(data.get('keys'), dict):
        data = data['keys']
    if not isinstance(data, dict):
        raise SystemExit('输入不是预期的 JSON 对象')
    out: dict[str, str] = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, str) and HEX32.match(k) and HEX64.match(v):
            out[k.lower()] = v.lower()
    return out


def existing_is_empty(path: str) -> bool:
    try:
        with open(path, 'r', encoding='utf-8') as f:
            txt = f.read().strip()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if not txt:
        return True
    try:
        return json.loads(txt) == {}
    except ValueError:
        return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--in', dest='inp', required=True, help='weflow 扫描结果 JSON')
    ap.add_argument('--db-dir', required=True, help='db_storage 目录')
    ap.add_argument('--out', required=True, help='输出 all_keys.json 路径')
    ap.add_argument('--strict', action='store_true', help='HMAC 校验不过的库不写入（默认只警告）')
    ap.add_argument('--force', action='store_true', help='允许覆盖已有的非空 --out')
    args = ap.parse_args()

    keymap = load_keymap(args.inp)
    print(f'输入里有效的 salt->key 条目: {len(keymap)}')
    if not keymap:
        print('没有可用密钥，未写入任何文件')
        return 1
    if not os.path.isdir(args.db_dir):
        print(f'db-dir 不存在: {args.db_dir}')
        return 1

    result: dict[str, dict[str, str]] = {}
    unmatched: list[str] = []
    bad_hmac: list[str] = []
    ok_hmac = 0
    used_salts: set[str] = set()
    for root, _dirs, files in os.walk(args.db_dir):
        for name in sorted(files):
            if not name.endswith('.db'):
                continue
            full = os.path.join(root, name)
            rel = os.path.relpath(full, args.db_dir).replace(os.sep, '/')
            try:
                with open(full, 'rb') as fh:
                    page1 = fh.read(PAGE_SZ)
            except OSError as e:
                print(f'  [跳过] 读不了 {rel}: {e.strerror}')
                continue
            if len(page1) < SALT_SZ:
                continue
            salt = page1[:SALT_SZ].hex()
            key = keymap.get(salt)
            if not key:
                unmatched.append(rel)
                continue
            verified = None
            if len(page1) == PAGE_SZ:
                verified = verify_enc_key(bytes.fromhex(key), page1)
            if verified is False:
                bad_hmac.append(rel)
                if args.strict:
                    continue
            elif verified:
                ok_hmac += 1
            result[rel] = {'enc_key': key}
            used_salts.add(salt)

    print(f'匹配到库: {len(result)}  (HMAC 通过 {ok_hmac}，HMAC 不过 {len(bad_hmac)})')
    for rel in sorted(result):
        flag = '' if rel not in bad_hmac else '   <-- HMAC 校验未通过'
        print(f'  + {rel}{flag}')
    if unmatched:
        print(f'没有密钥的库 ({len(unmatched)}): ' + ', '.join(sorted(unmatched)))
    stray = len(keymap) - len(used_salts)
    if stray:
        print(f'输入里有 {stray} 个密钥对应不上当前 db-dir 里的任何库（已忽略）')
    if not result:
        print('没有任何库匹配，未写入文件')
        return 1

    out = os.path.abspath(args.out)
    if not args.force and not existing_is_empty(out):
        print(f'{out} 已存在且非空，拒绝覆盖（先备份，再加 --force）')
        return 1
    d = os.path.dirname(out)
    fd, tmp = tempfile.mkstemp(prefix='.all_keys.', dir=d)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(result, f, indent=2, sort_keys=True)
            f.write('\n')
        os.replace(tmp, out)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    print(f'已写入 {out} (权限 0600)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
