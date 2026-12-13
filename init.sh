#!/bin/bash
# 提取微信数据库密钥：运行上游的 sudo wechat-cli init，再把 ~/.wechat-cli 交还给当前用户。
# 额外参数原样传给 wechat-cli init，例如 ./init.sh --force
set -euo pipefail
cd "$(dirname "$0")"
[ -x .venv/bin/wechat-cli ] || { echo "先运行 ./install.sh"; exit 1; }
pgrep -x WeChat >/dev/null || { echo "请先打开并登录微信"; exit 1; }

sudo .venv/bin/wechat-cli init "$@"

STATE="$HOME/.wechat-cli"
[ -f "$STATE/all_keys.json" ] || { echo "没有在 $STATE 里找到密钥文件，请看上面 wechat-cli init 的输出"; exit 1; }
# sudo 生成的文件属于 root；改回当前用户，密钥只允许自己读
sudo chown -R "$(id -un)" "$STATE"
chmod 700 "$STATE"
chmod 600 "$STATE"/*.json
.venv/bin/wechat-cli sessions --limit 1 --format text >/dev/null && echo "初始化完成，wechat-cli 已能读取微信数据。下一步运行 ./start.sh"
