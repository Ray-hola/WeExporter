#!/bin/bash
# 编出「微信监控转发.app」并装到 ~/Applications。只有改了 app/ 里的 Swift 才需要重跑：
# 重编后 macOS 把它当成新程序，要在「完全磁盘访问权限」里删掉旧的再加一次，通知也可能要重新允许。改项目里的 Python、网页不用重编。
set -euo pipefail
cd "$(dirname "$0")"
PROJ="$(cd .. && pwd -P)"
NAME="微信监控转发"
OUT="build/$NAME.app"
# 命令行工具更新时常常带一个比编译器新的 SDK，编不了；挑和编译器同一个 Swift 版本编出来的那个
SWIFT="$(xcrun swiftc --version 2>&1 | sed -n 's/.*Apple Swift version \([0-9]*\.[0-9]*\).*/\1/p' | head -1)"
# （环境里的 SDKROOT 也可能就是那个新的，一样先核对）
SDK=""
for s in ${SDKROOT:-} $(ls -d "$(xcode-select -p)"/SDKs/MacOSX*.*.sdk "$(xcode-select -p)"/Platforms/MacOSX.platform/Developer/SDKs/MacOSX*.*.sdk 2>/dev/null | sort -rV); do
  if grep -qs "swift-compiler-version: Apple Swift version $SWIFT" "$s"/usr/lib/swift/Swift.swiftmodule/*.swiftinterface; then SDK="$s"; break; fi
done
SDK="${SDK:-$(xcrun --sdk macosx --show-sdk-path)}"
export SDKROOT="$SDK"
echo "用 SDK：${SDK}（Swift ${SWIFT}）"
TARGET="$(uname -m)-apple-macosx13.0"

rm -rf build
mkdir -p "$OUT/Contents/MacOS" "$OUT/Contents/Resources"
xcrun swiftc -sdk "$SDK" -O -target "$TARGET" MakeIcon.swift -o build/make-icon
build/make-icon build/AppIcon.iconset
iconutil -c icns build/AppIcon.iconset -o "$OUT/Contents/Resources/AppIcon.icns"
xcrun swiftc -sdk "$SDK" -parse-as-library -O -target "$TARGET" WechatMonitor.swift \
  -o "$OUT/Contents/MacOS/WechatMonitor" -framework AppKit -framework WebKit -framework ServiceManagement

# 项目位置写进 Info.plist：app 从这里起控制台。没有 .venv 时用编译时 PATH 里的 python3
PYTHON="$(command -v python3 || echo /usr/bin/python3)"
/usr/bin/python3 - "$OUT" "$PROJ" "$PYTHON" <<'PY'
import pathlib, plistlib, sys
out, proj, python = sys.argv[1:]
with (pathlib.Path(out) / "Contents/Info.plist").open("wb") as f:
    plistlib.dump(dict(
        CFBundleName="微信监控转发", CFBundleDisplayName="微信监控转发", CFBundleIdentifier="io.github.ray-hola.weexporter.dev",
        CFBundleExecutable="WechatMonitor", CFBundlePackageType="APPL", CFBundleIconFile="AppIcon",
        CFBundleShortVersionString="1.0", CFBundleVersion="1", CFBundleDevelopmentRegion="zh_CN",
        LSMinimumSystemVersion="13.0", NSHighResolutionCapable=True, NSPrincipalClass="NSApplication",
        NSAppTransportSecurity={"NSAllowsLocalNetworking": True},
        WCProjectDir=proj, WCPython=python), f)
PY
codesign --force --sign - "$OUT"

# 先退出正在跑的旧版（它开的控制台会一起停），再装新的
if pgrep -xq WechatMonitor; then
  for id in io.github.ray-hola.weexporter.dev local.wechat-cli.monitor; do  # 旧 id 是改名前编的那版
    osascript -e "if application id \"$id\" is running then tell application id \"$id\" to quit" >/dev/null 2>&1 || true
  done
fi
mkdir -p "$HOME/Applications"
rm -rf "$HOME/Applications/$NAME.app"
ditto "$OUT" "$HOME/Applications/$NAME.app"
echo "已装好：$HOME/Applications/$NAME.app"
echo "第一次用：系统设置 → 隐私与安全性 → 完全磁盘访问权限，把它加进去并打开开关。"
echo "重编后：先在这个列表里删掉旧的「微信监控转发」，再加一次；通知也可能要重新允许（第一次弹通知时点允许）。"
