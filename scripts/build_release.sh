#!/bin/bash
# 打发行版「微信监控转发.app」：python.org 的 Python 3.15 改成在包里能跑，依赖 arm64、x86_64 合并，
# Swift 菜单栏程序和密钥扫描器各编两种架构，项目文件走白名单；由里到外 ad-hoc 签名、自检，
# 出 dist/WeExporter-<版本>.zip 和 .sha256。要联网（python.org 安装包、PyPI 轮子）和命令行工具（clang、swiftc、lipo）。
# 用法：scripts/build_release.sh <版本>（和仓库根目录的 VERSION 一致）
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd -P)"
V="${1:-}"
[ -n "$V" ] || { echo "用法：scripts/build_release.sh <版本>（和 VERSION 一致）"; exit 1; }

# 1. 版本参数和 VERSION 不一致就停
[ "$V" = "$(tr -d '[:space:]' < VERSION)" ] || { echo "版本 $V 和 VERSION 里的 $(cat VERSION) 不一致，已停止"; exit 1; }

# 出包前先跑全部测试（Python、node 单测、Swift 类型检查），有不过的就停
echo "== 测试"
"$ROOT/scripts/test_all.sh" || { echo "测试没通过，已停止（scripts/test_all.sh）"; exit 1; }

HOSTPY=/usr/bin/python3  # 跑 release_tools.py、写 Info.plist（同 app/build.sh）
TOOLS="$ROOT/scripts/release_tools.py"
NAME="微信监控转发"
W="$ROOT/build/release-$V"
CACHE="$ROOT/build/release-cache"
APP="$W/$NAME.app"
PYDIR="$APP/Contents/Resources/python"
PYBIN="$PYDIR/bin/python3"
SITE="$PYDIR/lib/python3.15/site-packages"
rm -rf "$W"
mkdir -p "$W" "$CACHE" "$APP/Contents/MacOS" "$APP/Contents/Resources"

sha() { shasum -a 256 "$1" | cut -d' ' -f1; }
sign() {  # ad-hoc 签一个；成功时不打「replacing existing signature」
  local out
  out="$(codesign --force --sign - --timestamp=none "$1" 2>&1)" || { printf '%s\n' "$out"; return 1; }
}
sign_tree() {  # 由里到外：Mach-O 按路径从深到浅签，嵌着的 .app（python.org 的 Python.app）在它里面的文件签完后整个签
  "$HOSTPY" "$TOOLS" sign-order "$1" > "$W/sign-order.txt"
  while IFS= read -r f; do sign "$f"; done < "$W/sign-order.txt"
}

# 选 SDK（同 app/build.sh）：命令行工具更新时常常带一个比编译器新的 SDK，编不了；挑和编译器同一个 Swift 版本编出来的那个
SWIFT="$(xcrun swiftc --version 2>&1 | sed -n 's/.*Apple Swift version \([0-9]*\.[0-9]*\).*/\1/p' | head -1)"
SDK=""
for s in ${SDKROOT:-} $(ls -d "$(xcode-select -p)"/SDKs/MacOSX*.*.sdk "$(xcode-select -p)"/Platforms/MacOSX.platform/Developer/SDKs/MacOSX*.*.sdk 2>/dev/null | sort -rV); do
  if grep -qs "swift-compiler-version: Apple Swift version $SWIFT" "$s"/usr/lib/swift/Swift.swiftmodule/*.swiftinterface; then SDK="$s"; break; fi
done
SDK="${SDK:-$(xcrun --sdk macosx --show-sdk-path)}"
export SDKROOT="$SDK"  # 第 4 步的 clang 也用它
echo "用 SDK：${SDK}（Swift ${SWIFT}）"

# 2. Python：钉死版本的 python.org 安装包，核对 sha256 和 PSF 签名，取出 framework 放进包里，加载路径改成相对的
echo "== Python"
LOCK="$ROOT/scripts/release.lock"
PY_URL="$(sed -n 's/^python_url=//p' "$LOCK")"
PY_TEAM="$(sed -n 's/^python_team=//p' "$LOCK")"
PY_SHA="$(sed -n 's/^python_sha256=//p' "$LOCK")"
PKG="$CACHE/${PY_URL##*/}"
if [ ! -f "$PKG" ] || { [ -n "$PY_SHA" ] && [ "$(sha "$PKG")" != "$PY_SHA" ]; }; then
  echo "下载 $PY_URL ..."
  curl -fL --retry 3 -o "$PKG.part" "$PY_URL"
  mv "$PKG.part" "$PKG"
fi
GOT="$(sha "$PKG")"
if [ -n "$PY_SHA" ] && [ "$GOT" != "$PY_SHA" ]; then
  echo "$PKG 的 sha256 是 ${GOT}，和 release.lock 里的 $PY_SHA 对不上，已停止"; exit 1
fi
# 签名闸（缓存里的旧包也每次都过）：pkgutil 要判定可信（退出 0）；输出逐行核对 Status 行和证书链第一项（release_tools.py psf-team）；
# Team ID 要和 release.lock 里的一致
SIG="$(pkgutil --check-signature "$PKG" 2>&1)" || { printf '%s\n' "$SIG"; echo "pkgutil 判定 $PKG 的签名不可信，已停止"; exit 1; }
TEAM="$(printf '%s\n' "$SIG" | "$HOSTPY" "$TOOLS" psf-team)" || { printf '%s\n' "$SIG"; echo "已停止"; exit 1; }
if [ -n "$PY_TEAM" ] && [ "$TEAM" != "$PY_TEAM" ]; then
  echo "签名的 Team ID 是 ${TEAM}，和 release.lock 里的 $PY_TEAM 对不上，已停止"; exit 1
fi
if [ -z "$PY_TEAM" ] || [ -z "$PY_SHA" ]; then
  echo "签名核对通过：Apple 签发的 Developer ID Installer: Python Software Foundation ($TEAM)。"
  echo "确认无误后把下面填进 scripts/release.lock，再重跑："
  [ -n "$PY_TEAM" ] || echo "python_team=$TEAM"
  [ -n "$PY_SHA" ] || echo "python_sha256=$GOT"
  exit 1
fi
pkgutil --expand-full "$PKG" "$W/python-pkg"
ditto "$W/python-pkg/Python_Framework.pkg/Payload/Versions/3.15" "$PYDIR"
chmod -R u+w "$PYDIR"
rm -f "$PYDIR"/bin/python*-intel64 "$PYDIR/Resources/Info.plist"
# 去掉完全不用的 Tcl/Tk/IDLE/turtle（它们在 framework 版本根目录带非 Mach-O 文件，签名写进扩展属性，zip 去扩展属性后会报 -67062「已损坏」）
rm -rf "$PYDIR/Frameworks/Tcl.framework" "$PYDIR/Frameworks/Tk.framework" \
       "$PYDIR/lib/python3.15/tkinter" "$PYDIR/lib/python3.15/idlelib" "$PYDIR/lib/python3.15/turtledemo" \
       "$PYDIR/lib/python3.15/turtle.py" "$PYDIR"/lib/python3.15/lib-dynload/_tkinter*
rmdir "$PYDIR/Frameworks" 2>/dev/null || true
find "$PYDIR" -type l ! -exec test -e {} \; -delete
"$HOSTPY" "$TOOLS" relocate "$PYDIR" /Library/Frameworks/Python.framework/Versions/3.15/
# install_name_tool 改过的文件，原来的 PSF 签名就失效了，Apple 芯片上一跑就被杀；
# 下面要用包里的 Python 跑 pip、预编，先 ad-hoc 签一遍（第 7 步整包再签）
sign_tree "$PYDIR"

# 3. 依赖：按 release-requirements.txt 的版本和哈希，arm64、x86_64 各下一份轮子、各装一份，再逐个 Mach-O 合并
echo "== 依赖"
"$PYBIN" -m venv "$W/pip-env"  # 用包里的 Python 建个临时环境跑 pip，不往包里装 pip
while IFS= read -r _pip_var; do unset "$_pip_var"; done < <(compgen -v PIP_ || true)
export PIP_CONFIG_FILE=/dev/null PIP_CACHE_DIR="$W/pip-cache"
PIP=("$W/pip-env/bin/python" -m pip --disable-pip-version-check)
for a in arm64 x86_64; do
  "${PIP[@]}" download --quiet --only-binary=:all: --require-hashes --python-version 3.15 --implementation cp \
    --platform "macosx_11_0_$a" -r "$ROOT/scripts/release-requirements.txt" -d "$W/wheels-$a"
  "${PIP[@]}" install --quiet --no-index --no-deps --only-binary=:all: --python-version 3.15 --implementation cp \
    --platform "macosx_11_0_$a" --target "$W/site-$a" "$W/wheels-$a"/*.whl
done
"$HOSTPY" "$TOOLS" merge "$W/site-arm64" "$W/site-x86_64"
# wechat-cli 是纯 Python，版本号写死在 main.py 里、不读包元数据：直接复制 vendor/ 里的包目录，不用 pip 现场构建
# （构建要临时下载没钉死的 setuptools、wheel）。开发机上留的 __pycache__ 不要，第 6 步用包里的 Python 重新预编
cp -R "$ROOT/vendor/wechat-cli-0.2.4/wechat_cli" "$W/site-arm64/wechat_cli"
find "$W/site-arm64/wechat_cli" -name __pycache__ -prune -exec rm -rf {} +
ditto "$W/site-arm64" "$SITE"
rm -rf "$SITE/bin"  # pip 生成的入口脚本写死了构建机上的路径，不要

# 4. 密钥扫描器：从上游的 C 源码编 arm64、x86_64 两份（覆盖上游自带的 arm64 那份）
echo "== 密钥扫描器"
for a in arm64 x86_64; do
  clang -O2 -arch "$a" -mmacosx-version-min=11.0 -o "$SITE/wechat_cli/bin/find_all_keys_macos.$a" \
    "$SITE/wechat_cli/bin/find_all_keys_macos.c"
done

# 5. 菜单栏程序：照 app/build.sh 编，arm64、x86_64 各一份再合成一个
echo "== 菜单栏程序"
xcrun swiftc -sdk "$SDK" -O -target "$(uname -m)-apple-macosx13.0" "$ROOT/app/MakeIcon.swift" -o "$W/make-icon"
"$W/make-icon" "$W/AppIcon.iconset"
iconutil -c icns "$W/AppIcon.iconset" -o "$APP/Contents/Resources/AppIcon.icns"
for a in arm64 x86_64; do
  xcrun swiftc -sdk "$SDK" -parse-as-library -O -target "$a-apple-macosx13.0" "$ROOT/app/WechatMonitor.swift" \
    -o "$W/WechatMonitor.$a" -framework AppKit -framework WebKit -framework ServiceManagement
done
lipo -create "$W/WechatMonitor.arm64" "$W/WechatMonitor.x86_64" -output "$APP/Contents/MacOS/WechatMonitor"
# 键同 app/build.sh，换发行版的 bundle ID 和版本号；不写 WCProjectDir、WCPython（发行版用包里的 Python 和项目文件）
"$HOSTPY" - "$APP" "$V" <<'PY'
import pathlib, plistlib, sys
app, version = sys.argv[1:]
with (pathlib.Path(app) / "Contents/Info.plist").open("wb") as f:
    plistlib.dump(dict(
        CFBundleName="微信监控转发", CFBundleDisplayName="微信监控转发", CFBundleIdentifier="io.github.ray-hola.weexporter",
        CFBundleExecutable="WechatMonitor", CFBundlePackageType="APPL", CFBundleIconFile="AppIcon",
        CFBundleShortVersionString=version, CFBundleVersion=version, CFBundleDevelopmentRegion="zh_CN",
        LSMinimumSystemVersion="13.0", NSHighResolutionCapable=True, NSPrincipalClass="NSApplication",
        NSAppTransportSecurity={"NSAllowsLocalNetworking": True}), f)
PY

# 6. 项目文件：沿用 build_bundle.sh 的白名单和去敏扫描（扫到就整个停），再预编 .pyc（包里不让 Python 写缓存）
echo "== 项目文件"
"$ROOT/scripts/build_bundle.sh" --stage "$W/stage"
P="$APP/Contents/Resources/project"
mkdir -p "$P"
cp "$W"/stage/*.py "$W/stage/we-exporter" "$W/stage/VERSION" "$W/stage/LICENSE" "$W/stage/NOTICE" "$P/"
cp -R "$W/stage/web" "$P/web"
mkdir -p "$P/vendor"
cp -R "$W/stage/vendor/weflow-dbkey" "$P/vendor/weflow-dbkey"
# 标准库也预编：python.org 安装器是装完才编 .pyc 的，取出来的 framework 里可能没有；test/ 里有故意写错的文件，跳过
"$PYBIN" -m compileall -q -j0 -x '/python3\.15/(test|site-packages)/' "$PYDIR/lib/python3.15"
"$PYBIN" -m compileall -q "$P" "$SITE"

# 7. 签名：由里到外逐个 ad-hoc 签，最后整个 app 签一次（不加 --options runtime、不加 --deep），然后核验
echo "== 签名"
xattr -crs "$APP"  # Finder 信息之类的扩展属性会让 codesign 报错（-s 作用于符号链接本身）
sign_tree "$APP"
sign "$APP"
codesign --verify --deep --strict "$APP"
"$HOSTPY" "$TOOLS" check "$APP"

# 8. 自检：两种架构下包里的 Python 都能 import、跑得起 wechat-cli、读得到系统证书；扫描器架构对。任一失败就不出包
#    -B：不往包里写 .pyc（写了签名就坏了，自检完再核一次签名）
echo "== 自检"
SELF_HOME="$W/selfcheck-home"
mkdir -p "$SELF_HOME"
selfcheck() {
  arch "-$1" env -i HOME="$SELF_HOME" "$PYBIN" -I -B -c \
    'import platform, sys, wechat_cli, Crypto, zstandard, pysilk; assert platform.machine() == sys.argv[2], platform.machine(); assert sys.prefix.startswith(sys.argv[1]), sys.prefix; sys.path.insert(0, sys.argv[3]); import wechat_fastdb, wechat_keys, wechat_setup, wechat_updater, weexporter_web; assert (wechat_keys.SCANNER_DIR / "macos_dbkey_scan.py").is_file(); assert (wechat_keys.SCANNER_DIR / "convert_keys.py").is_file()' \
    "$APP" "$1" "$P"
  arch "-$1" env -i HOME="$SELF_HOME" "$PYBIN" -I -B -m wechat_cli.main --help > /dev/null
  # python.org 的 Python 不读钥匙串，app 起控制台时设 SSL_CERT_FILE=/etc/ssl/cert.pem；这里确认读得到证书（不联网）
  arch "-$1" env -i HOME="$SELF_HOME" SSL_CERT_FILE=/etc/ssl/cert.pem "$PYBIN" -I -B -c \
    'import ssl; n = ssl.create_default_context().cert_store_stats()["x509_ca"]; assert n > 0, n'
  echo "自检通过：$1"
}
selfcheck arm64
if arch -x86_64 /usr/bin/true 2>/dev/null; then selfcheck x86_64; else echo "提示：这台 Mac 没装 Rosetta，跳过 x86_64 自检"; fi
for a in arm64 x86_64; do
  case "$(file -b "$SITE/wechat_cli/bin/find_all_keys_macos.$a")" in
    *"$a"*) ;;
    *) echo "密钥扫描器 find_all_keys_macos.$a 不是 $a 的，已停止"; exit 1 ;;
  esac
done
codesign --verify --deep --strict "$APP"

# 9. 出包（--norsrc：不把 macOS 的 com.apple.provenance 等扩展属性打成包内 ._* 文件，否则第三方解压工具解出 ._* 会破坏签名报「已损坏」）
mkdir -p "$ROOT/dist"
ZIP="$ROOT/dist/WeExporter-$V.zip"
rm -f "$ZIP" "$ZIP.sha256"
ditto -c -k --norsrc --keepParent "$APP" "$ZIP"
# 两种解压方式（系统双击 ditto 与命令行/第三方 unzip）解出来都必须过深层严格签名核验，任一不过就不留坏包
mkdir -p "$W/verify-ditto" "$W/verify-unzip"
ditto -x -k "$ZIP" "$W/verify-ditto"
codesign --verify --deep --strict "$W/verify-ditto/$NAME.app"
unzip -q "$ZIP" -d "$W/verify-unzip"
codesign --verify --deep --strict "$W/verify-unzip/$NAME.app"
(cd "$ROOT/dist" && shasum -a 256 "WeExporter-$V.zip" > "WeExporter-$V.zip.sha256")
echo "已生成："
echo "  ${ZIP}（$(du -h "$ZIP" | cut -f1 | tr -d ' ')）"
echo "  $ZIP.sha256（$(du -h "$ZIP.sha256" | cut -f1 | tr -d ' ')）"
