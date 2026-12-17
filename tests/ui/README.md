# 控制台页面检查（只用于开发，不进发行包）

- 装：`npm install --prefix tests/ui`（装 playwright-core 1.62.1，用本机 Google Chrome）；没网就设 `PLAYWRIGHT_CORE=<别处 playwright-core 1.62.1 的目录>`。
- 跑：`node tests/ui/check.cjs [--scheme light|dark] [--width 1280|390] [--only 页名,…]`，最后两行是 `CHECKS: x/y`、`ERRORS: none`，截图在 `tests/ui/shots/<scheme>-<width>/`；node 单测是 `node --test "tests/ui/unit/*.test.mjs"`。
- 四种模式：`for s in light dark; do for w in 1280 390; do node tests/ui/check.cjs --scheme $s --width $w; done; done`。
