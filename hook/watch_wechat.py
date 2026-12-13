#!/usr/bin/env python3
"""监视微信消息库的文件变化，变化稳定后调用 hook。

只看 message_N.db 和 message_N.db-wal 的修改时间和大小，不打开、不解密、不读取聊天内容。
配置、密钥、日志都放在本脚本所在文件夹：
  config.json   hook_url，以及可选的 message_dir
  webhook.key   hook 密钥，不要提交到 git
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
KEY_PATH = os.path.join(HERE, "webhook.key")
STATE_PATH = os.path.join(HERE, "watch_state.json")
LOG_PATH = os.path.join(HERE, "watch.log")
PID_PATH = os.path.join(HERE, "watch.pid")
WECHAT_CLI_CONFIG = os.path.expanduser("~/.wechat-cli/config.json")
POLL_SEC = 3
QUIET_SEC = 8


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S") + " " + msg + "\n"
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line)
    try:
        os.chmod(LOG_PATH, 0o600)
    except OSError:
        pass


def load_config():
    if not os.path.exists(CONFIG_PATH):
        return {}
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def discover_message_dir(configured):
    if configured:
        return os.path.expanduser(configured)
    # 微信容器目录不让列目录，没法通配查找；用 wechat-cli 初始化时记下的 db_dir
    try:
        with open(WECHAT_CLI_CONFIG, encoding="utf-8") as f:
            return os.path.join(json.load(f)["db_dir"], "message")
    except (OSError, KeyError, ValueError):
        raise SystemExit("找不到微信消息库目录：请在 config.json 里设置 message_dir，或先初始化 wechat-cli")


def stat_of(msg_dir, name):
    try:
        st = os.stat(os.path.join(msg_dir, name))
        return (name, st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return None


def fingerprint(msg_dir):
    # 微信的容器目录不让列目录（EPERM），只能按文件名 stat。
    # 消息多了微信会分出 message_1.db 等新库，从 0 往上探到第一个不存在的为止。
    parts = []
    n = 0
    while True:
        db = stat_of(msg_dir, "message_%d.db" % n)
        if db is None:
            return parts
        wal = "message_%d.db-wal" % n
        parts += [db, stat_of(msg_dir, wal) or (wal, None, None)]
        n += 1


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)
    os.chmod(STATE_PATH, 0o600)


def read_key():
    try:
        with open(KEY_PATH, encoding="utf-8") as f:
            key = f.read().strip()
        return key or None
    except FileNotFoundError:
        return None


def post_hook(hook_url):
    key = read_key()
    if not key:
        log("检测到变化，但同一文件夹里还没有 webhook.key，这次没有调用 hook")
        return False
    if not hook_url:
        log("检测到变化，但 config.json 里没有 hook_url，这次没有调用 hook")
        return False
    body = json.dumps({"event": "wechat-db-changed"}).encode()
    req = urllib.request.Request(
        hook_url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + key,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            log("已调用 hook，HTTP %s" % resp.status)
            return 200 <= resp.status < 300
    except urllib.error.HTTPError as e:
        log("调用 hook 失败，HTTP %s" % e.code)
        return False
    except Exception as e:
        log("调用 hook 失败：%s" % type(e).__name__)
        return False


def main():
    os.chmod(HERE, 0o700)
    cfg = load_config()
    msg_dir = discover_message_dir(cfg.get("message_dir") or "")
    hook_url = (cfg.get("hook_url") or "").strip()
    with open(PID_PATH, "w") as f:
        f.write(str(os.getpid()))
    os.chmod(PID_PATH, 0o600)
    last = fingerprint(msg_dir)
    if not last:
        raise SystemExit("在 %s 里找不到 message_0.db，请检查 config.json 的 message_dir" % msg_dir)
    log("监视开始")
    pending = False
    changed_at = 0.0
    while True:
        time.sleep(POLL_SEC)
        now_fp = fingerprint(msg_dir)
        if now_fp != last:
            last = now_fp
            pending = True
            changed_at = time.time()
            continue
        if pending and time.time() - changed_at >= QUIET_SEC:
            pending = False
            ok = post_hook(hook_url)
            state = load_state()
            state["last_change_epoch"] = int(time.time())
            state["last_hook_ok"] = ok
            state["key_present"] = bool(read_key())
            save_state(state)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("监视停止")
        sys.exit(0)
