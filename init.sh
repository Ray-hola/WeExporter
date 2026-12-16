#!/bin/bash
# 提取微信数据库密钥（支持微信 4.1.8+/4.2.x）：经 wechat_keys.py extract 读取内存中的异或掩码密钥并交还 ~/.wechat-cli。
set -euo pipefail
ROOT="$(CDPATH= cd "$(dirname "$0")" && pwd -P)"
cd "$ROOT"
PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || { echo "先运行 ./install.sh"; exit 1; }
pgrep -x WeChat >/dev/null || { echo "请先打开并登录微信（如尚未重签微信，建议运行 ./start.sh 按设置向导完成重签与提取）"; exit 1; }

DB_DIR="$("$PY" -c 'import sys, wechat_wxapp as wx; a = wx.current_account(); print(a / "db_storage" if a else ""); sys.exit(0 if a else 1)')" \
  || { echo "找不到微信数据目录：请确认终端已有「完全磁盘访问权限」，且微信已登录"; exit 1; }

if ! "$PY" -c 'import sys, wechat_wxapp as wx; sys.exit(0 if wx.signature().get("task_allow") else 1)'; then
  echo "提示：当前微信尚未重签（缺少 get-task-allow），直接扫描内存可能被系统拦截；建议运行 ./start.sh 按设置向导完成重签。"
fi

sudo "$PY" -IB "$ROOT/wechat_keys.py" extract "$ROOT/vendor/weflow-dbkey" "$DB_DIR" "$(id -un)"

"$PY" "$ROOT/wechat_cli_plus.py" sessions --limit 1 --format text >/dev/null \
  && echo "初始化完成，已能读取微信数据。下一步运行 ./start.sh"
