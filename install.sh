#!/bin/bash
# 一步安装：建 .venv，从 vendor/ 的源码装 wechat-cli 0.2.4。不改动微信，不读取聊天内容。
set -euo pipefail
cd "$(dirname "$0")"
UPSTREAM=vendor/wechat-cli-0.2.4

[ "$(uname -s)" = Darwin ] || { echo "只支持 macOS"; exit 1; }

PY=""
for c in python3.15 python3.14 python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    PY="$(command -v "$c")"
    break
  fi
done
[ -n "$PY" ] || { echo "需要 Python 3.10 或更高版本，可用 brew install python 安装"; exit 1; }
echo "使用 $PY"

if [ "$(uname -m)" = x86_64 ] && [ ! -f "$UPSTREAM/wechat_cli/bin/find_all_keys_macos.x86_64" ]; then
  # 上游只附了 arm64 的密钥提取程序，Intel Mac 用同目录的 C 源码现场编译
  command -v clang >/dev/null 2>&1 || { echo "Intel Mac 需先安装命令行工具：xcode-select --install"; exit 1; }
  clang -O2 -o "$UPSTREAM/wechat_cli/bin/find_all_keys_macos.x86_64" "$UPSTREAM/wechat_cli/bin/find_all_keys_macos.c"
fi

[ -d .venv ] || "$PY" -m venv .venv
echo "安装 wechat-cli 0.2.4 及依赖（第一次需要联网）..."
# 从临时副本安装：直接装源码目录，pip 会在 vendor/ 里留下 build/ 和 *.egg-info
SRC_COPY="$(mktemp -d)"
trap 'rm -rf "$SRC_COPY"' EXIT
cp -R "$UPSTREAM" "$SRC_COPY/"
.venv/bin/pip install --quiet --disable-pip-version-check "$SRC_COPY/$(basename "$UPSTREAM")"
# 语音解码（SILK → WAV），控制台里播放语音用；装不上不影响其他功能
.venv/bin/pip install --quiet --disable-pip-version-check "silk-python>=0.2.9,<0.3" \
  || echo "语音解码库 silk-python 没装上：语音消息不能播放，其他功能照常"
mkdir -p .local && chmod 700 .local

echo
echo "安装完成。下一步："
echo "  1. 打开并登录微信"
echo "  2. 运行 ./start.sh 打开控制台，在「① 初始化」里点「提取密钥」"
echo "     （也可以先在终端运行 ./init.sh 提取密钥，需要输入本机密码）"
