#!/bin/bash
# 一条命令跑全部测试，任一不过就非零退出：
#   1. tests/test_*.py，用项目 .venv 的 Python 逐个跑；退出码不是 0、或最后的 `FAILS: N` 不是 0（没打出来也算），都算不过
#   2. node 单测 tests/ui/unit/*.test.mjs（要 Node.js 21 以上，--test 才认通配符）
#   3. Swift 类型检查 app/WechatMonitor.swift（只检查不编，不碰装好的 app）
# 不跑页面检查 tests/ui/check.cjs：它要本机装的 playwright-core 和 Google Chrome，见 tests/ui/README.md。
# 用法：scripts/test_all.sh。build_release.sh 出包前先跑它；GitHub Actions 见 .github/workflows/test.yml。
set -uo pipefail
cd "$(dirname "$0")/.."
PY=.venv/bin/python
[ -x "$PY" ] || { echo "没有 .venv：先运行 ./install.sh"; exit 1; }

LOG="$(mktemp -d)"
trap 'rm -rf "$LOG"' EXIT
bad=()
start=$SECONDS

# 1. Python：通过的只打一行；不过的打出除 PASS 行以外的全部输出（FAIL 行、报错栈）
total=0
nsuite=0
for t in tests/test_*.py; do
  n="$(basename "$t" .py)"
  s=$SECONDS
  "$PY" -u "$t" > "$LOG/$n.log" 2>&1
  rc=$?
  fails="$(grep -E '^FAILS: [0-9]+$' "$LOG/$n.log" | tail -n 1)"
  checks="$(grep -cE '^(PASS|FAIL) ' "$LOG/$n.log")"
  total=$((total + checks))
  nsuite=$((nsuite + 1))
  if [ "$rc" -eq 0 ] && [ "$fails" = "FAILS: 0" ]; then
    printf '通过  %-22s %4d 项  %3d 秒\n' "$n" "$checks" $((SECONDS - s))
  else
    printf '不过  %-22s 退出码 %d，%s\n' "$n" "$rc" "${fails:-没打出 FAILS 行}"
    grep -v '^PASS ' "$LOG/$n.log" | sed 's/^/    /'
    bad+=("$n")
  fi
done
echo "Python：$nsuite 个脚本，共 $total 项"

# 2. node 单测
if ! command -v node > /dev/null; then
  echo "不过  node 单测：找不到 node"
  bad+=("node")
elif node --test "tests/ui/unit/*.test.mjs" > "$LOG/node.log" 2>&1; then
  echo "通过  node 单测 $(sed -n 's/^# pass //p' "$LOG/node.log")/$(sed -n 's/^# tests //p' "$LOG/node.log")"
else
  echo "不过  node 单测"
  sed 's/^/    /' "$LOG/node.log"
  bad+=("node")
fi

# 3. Swift 类型检查。选 SDK 照抄 app/build.sh：命令行工具更新时常常带一个比编译器新的 SDK，编不了；
#    挑和编译器同一个 Swift 版本编出来的那个（环境里的 SDKROOT 也可能就是那个新的，一样先核对）
SWIFT="$(xcrun swiftc --version 2>&1 | sed -n 's/.*Apple Swift version \([0-9]*\.[0-9]*\).*/\1/p' | head -1)"
SDK=""
for s in ${SDKROOT:-} $(ls -d "$(xcode-select -p)"/SDKs/MacOSX*.*.sdk "$(xcode-select -p)"/Platforms/MacOSX.platform/Developer/SDKs/MacOSX*.*.sdk 2>/dev/null | sort -rV); do
  if grep -qs "swift-compiler-version: Apple Swift version $SWIFT" "$s"/usr/lib/swift/Swift.swiftmodule/*.swiftinterface; then SDK="$s"; break; fi
done
SDK="${SDK:-$(xcrun --sdk macosx --show-sdk-path)}"
if SDKROOT="$SDK" xcrun swiftc -sdk "$SDK" -typecheck -parse-as-library -target "$(uname -m)-apple-macosx13.0" \
     app/WechatMonitor.swift > "$LOG/swift.log" 2>&1; then
  echo "通过  Swift 类型检查（Swift ${SWIFT}，SDK $(basename "$SDK")）"
else
  echo "不过  Swift 类型检查（Swift ${SWIFT}，SDK ${SDK}）"
  sed 's/^/    /' "$LOG/swift.log"
  bad+=("swift")
fi

echo "用时 $((SECONDS - start)) 秒"
if [ ${#bad[@]} -gt 0 ]; then
  echo "没通过：${bad[*]}"
  exit 1
fi
echo "全部通过"
