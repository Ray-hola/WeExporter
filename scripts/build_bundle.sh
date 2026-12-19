#!/bin/bash
# 打成可分发的 zip：白名单只收源码和示例，带去敏扫描，发现敏感信息就不出包。
# 用法：scripts/build_bundle.sh [输出路径.zip]
#       scripts/build_bundle.sh --stage <目录>   只按白名单放进 <目录>（要空的）、做去敏扫描，不打 zip（发版脚本用）
set -euo pipefail
cd "$(dirname "$0")/.."
SRC="$(pwd)"
NAME=wechat-cli-monitor
if [ "${1:-}" = --stage ]; then
  [ $# -eq 2 ] || { echo "用法：scripts/build_bundle.sh --stage <目录>"; exit 1; }
  B="$2"
  case "$B" in /*) ;; *) B="$(pwd)/$B" ;; esac
  [ ! -e "$B" ] || [ -z "$(ls -A "$B")" ] || { echo "$B 不是空目录，已停止"; exit 1; }
  OUT=""
else
  OUT="${1:-$(dirname "$SRC")/$NAME-$(date +%Y%m%d).zip}"
  case "$OUT" in /*) ;; *) OUT="$(pwd)/$OUT" ;; esac
  STAGE="$(mktemp -d)"
  trap 'rm -rf "$STAGE"' EXIT
  B="$STAGE/$NAME"
fi
mkdir -p "$B/web/js"

# 只收这些（白名单），其余一律不进包
for f in README.md LICENSE NOTICE .gitignore install.sh init.sh start.sh we-exporter \
         weexporter_cli.py wechat_cli_plus.py wechat_fastdb.py wechat_media.py weexporter_web.py wechat_pipeline.py wechat_destinations.py wechat_monitor.py \
         wechat_settings.py wechat_inbox.py wechat_records.py wechat_links.py wechat_yuanbao.py wechat_contacts.py \
         wechat_sources.py wechat_outbox.py wechat_sender.py wechat_feed.py wechat_backfill.py \
         wechat_diagnose.py wechat_wxapp.py wechat_privileged.py wechat_keys.py wechat_setup.py wechat_updater.py VERSION; do
  cp "$SRC/$f" "$B/"
done
cp "$SRC"/web/index.html "$SRC"/web/app.js "$SRC"/web/style.css "$SRC"/web/icon.svg "$B/web/"
cp "$SRC"/web/js/*.js "$B/web/js/"  # 页面按 /js/*.js 加载 ES 模块
mkdir -p "$B/docs"
cp "$SRC"/docs/protocol.md "$SRC"/docs/message-json.md "$B/docs/"  # README 和协议文档互相链着，一起带上
mkdir -p "$B/scripts"
cp "$SRC"/scripts/media_probe.py "$SRC"/scripts/export_links.py "$B/scripts/"
cp -R "$SRC/vendor" "$B/vendor"
# install.sh 里 pip 从源码装会在 vendor 下留 build/ 和 *.egg-info，连同可能残留的字节码一并清掉，不进包
rm -rf "$B"/vendor/*/build "$B"/vendor/*/*.egg-info
find "$B" -name __pycache__ -prune -exec rm -rf {} +
find "$B" \( -name '*.pyc' -o -name '*.pyo' \) -delete

xattr -cr "$B"
find "$B" -name .DS_Store -delete
find "$B" -type f -exec chmod 644 {} +
find "$B" -type d -exec chmod 755 {} +
chmod 755 "$B"/install.sh "$B"/init.sh "$B"/start.sh "$B"/we-exporter \
  "$B"/vendor/wechat-cli-0.2.4/wechat_cli/bin/find_all_keys_macos.arm64

# 去敏：扫自己的文件（不扫上游 wechat-cli-0.2.4 源码）
scan="$(grep -rInE '/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+/|wxid_[A-Za-z0-9]{6,}|Bearer [A-Za-z0-9_.-]{20,}|[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z.]{2,}|https?://[^ ]*[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-' "$B" --exclude-dir=wechat-cli-0.2.4 || true)"
scan="$scan
$(grep -rInw "$(id -un)" "$B" --exclude-dir=wechat-cli-0.2.4 || true)"
if [ -n "$(printf '%s' "$scan" | sed '/^$/d')" ]; then
  echo "发现疑似敏感信息："; printf '%s\n' "$scan"; echo "已停止打包"; exit 1
fi
if [ -z "$OUT" ]; then echo "已放到 ${B}（白名单 + 去敏扫描通过）"; exit 0; fi

rm -f "$OUT"
(cd "$STAGE" && zip -qrX "$OUT" "$NAME")
echo "已生成 $OUT"
echo "  $(du -h "$OUT" | cut -f1)，$(unzip -Z1 "$OUT" | grep -vc '/$') 个文件，sha256 $(shasum -a 256 "$OUT" | cut -d' ' -f1)"
