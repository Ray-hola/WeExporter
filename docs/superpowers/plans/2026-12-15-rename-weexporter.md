# 改名 WeExporter（方案 A）Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 本项目自己的名字统一成 WeExporter：命令 `we-exporter`、入口模块 `weexporter_cli` / `weexporter_web`、开发版配置目录和 bundle id 换新名，旧命令留一版转发壳。

**Architecture:** 纯改名加两处小逻辑：`default_config()` 多一级旧目录回退；`app/build.sh` 按新旧两个 bundle id 各退一次。上游零件（`vendor/`、`wechat_cli` 包、`~/.wechat-cli/`、`wechat_cli_plus.py`）、对外合约和 22 个 `wechat_*` 领域模块都不动。

**Tech Stack:** Python 3.15（项目 `.venv`），测试是自带的 `checks` 框架（`.venv/bin/python tests/<文件>.py`，结尾打印 `FAILS: 0`），Swift（只做 typecheck），bash。

**Spec:** `docs/superpowers/specs/2026-12-15-rename-weexporter-design.md`

## Global Constraints

- 新名字一字不差：命令 `we-exporter`；模块 `weexporter_cli.py`、`weexporter_web.py`；配置目录 `~/.config/we-exporter/`；开发版 bundle id `io.github.ray-hola.weexporter.dev`。
- 不改：`vendor/**`、`wechat_cli_plus.py` 的文件名、`~/.wechat-cli`、`WECHAT_CLI_BIN`、`WECHAT_CLI_CONFIG`、`WECHAT_PLUS_*`、`WECHAT_MONITOR_*`、`QIANSHAO_WECHAT_UPLOAD_TOKEN`、`wechat-message/1`、`X-Wechat-Signature`、app 显示名「微信监控转发」、`WCProjectDir` / `WCPython`、`api/`、`hook/`、`docs/superpowers/` 里已有的文档。
- 文件改名用 `git mv`（保留历史）；**不提交**，全部做完、Ray 说了才提交。提交身份 `ray <ruixupeng@gmail.com>`，不加 Claude 署名（WeExporter 惯例）。
- **绝不运行** `app/build.sh`（会替换 Ray 装着的开发版 app，丢完全磁盘访问权限）和 `scripts/build_release.sh`（会覆盖本地 `dist/` 里和已发布附件对应的 1.0.0 包）。Swift 只做 `swiftc -typecheck`。
- 测试只用临时 HOME / XDG_CONFIG_HOME，不碰真的 `~/.config`、`.local/`、`~/.wechat-cli`。
- 用户可见文字是中文，口吻同现有代码。

## Review Focus

1. **Ray 还没重编的开发版 app** 会照旧跑 `<项目>/wechat-cli-upload web --port 8765`：旧壳必须原样转发参数和退出码 → Task 1 用旧壳重跑「端口被占」那条测试。
2. **Ray 现在的数据在 `.local/`**（没设 XDG、`~/.config` 下两个目录都没有 config.json）：不能被换到一个空的新目录 → Task 2 情况 ④。
3. **新目录被别的功能先建出来、里面没有 config.json**（比如只有 `links-before/`），旧目录有 config.json：必须继续用旧目录 → Task 2 情况 ⑤。
4. **工作副本或运行副本里残留旧的根目录 `wechat_cli.py`**：`wechat_cli_plus.py` 仍要导到上游包，不能被它遮住 → Task 1 的残留文件测试。
5. **打包白名单或发行版自检还引用旧文件名**：要到下次发版才炸 → Task 3 实跑 `build_bundle.sh --stage`，并用暂存出来的副本跑 `we-exporter --help` 和自检 import。

---

### Task 1: 入口改名 + 旧命令转发壳

**Files:**
- Rename: `wechat_cli.py` → `weexporter_cli.py`；`wechat_cli_web.py` → `weexporter_web.py`；`wechat-cli-upload` → `we-exporter`
- Create: `wechat-cli-upload`（新的转发壳，755）
- Modify: `weexporter_cli.py:324`、`weexporter_cli.py:337`、`we-exporter:2`、`wechat_destinations.py:30`、`scripts/export_links.py:16,32`、`start.sh:7`、`wechat_cli_plus.py:707`（只改注释）、`wechat_setup.py:3`、`wechat_pipeline.py:31`（只改注释）
- Test: `tests/test_console.py:23,449,2671` 及新加两条

**Interfaces:**
- Produces: 模块 `weexporter_cli`（原 `wechat_cli` 的全部名字不变：`main`、`default_config`、`gateway_origin`、`keychain_token`、`upload_token`、`NoRedirect`、`TOKEN`、`BATCHES`…）；模块 `weexporter_web`（`serve`、`make_server`、`ASSETS` 等不变）；可执行文件 `we-exporter`、`wechat-cli-upload`。

- [ ] **Step 1: 改测试（先红）**
  - `tests/test_console.py:23` → `import weexporter_web as web`
  - `:449` 注释 → `# 真包集成：项目 .venv 在时，验证替换确实接进了上游的格式化`
  - `:2671` 把 `"wechat-cli-upload"` 换成 `"we-exporter"`；紧接着用同样的参数、同样的临时 HOME/XDG 再跑一次 `wechat-cli-upload`，加一条：
    `check("旧命令 wechat-cli-upload 转发到 we-exporter：端口被占时同样提示", old.returncode == 1 and "已被占用" in old.stderr and "Ctrl+C" in old.stderr, old.stderr)`
  - 在「真包集成」块里（同样只在 `.venv/bin/python` 存在时跑）加残留文件测试：临时目录 T 里放 `wechat_cli_plus.py` 的副本，再写一个 `T/wechat_cli.py`，内容 `raise SystemExit("stale shadow")`；运行 `[vpy, str(T / "wechat_cli_plus.py"), "--help"]`，env 里 `PYTHONPATH=PROJ`、HOME/XDG 指临时目录：
    `check("根目录残留旧 wechat_cli.py 时 plus 仍导到上游包", r.returncode == 0 and "stale shadow" not in r.stdout + r.stderr, r.stdout + r.stderr)`

- [ ] **Step 2: 跑测试，确认失败**
  Run: `cd tests && ../.venv/bin/python -u test_console.py 2>&1 | grep -E '^FAIL |^FAILS|ModuleNotFound'`
  Expected: `ModuleNotFoundError: No module named 'weexporter_web'`

- [ ] **Step 3: 改名和改引用**
  - `git mv wechat_cli.py weexporter_cli.py`、`git mv wechat_cli_web.py weexporter_web.py`、`git mv wechat-cli-upload we-exporter`
  - `we-exporter:2` → `from weexporter_cli import main`
  - `weexporter_cli.py:324` → `from weexporter_web import serve`；`:337` 文案 → `配置已保存。运行 we-exporter upload 开始上传。`
  - `wechat_destinations.py:30` → `import weexporter_cli as gateway`
  - `scripts/export_links.py:16` → `import weexporter_cli  # noqa: E402`；`:32` → `weexporter_cli.default_config()`
  - `start.sh:7` → `exec "$root/we-exporter" "$@"`
  - `wechat_cli_plus.py:707` 注释 → `# 防根目录残留旧版 wechat_cli.py（现名 weexporter_cli.py）遮住上游 wechat_cli 包：先把根目录挤出导入路径`（下一行逻辑不动）
  - `wechat_setup.py:3`、`wechat_pipeline.py:31` 注释里的 `wechat_cli_web` → `weexporter_web`
  - 新建 `wechat-cli-upload`，`chmod 755`，内容恰好是：
    ```python
    #!/usr/bin/env python3
    # 旧名：转发到 we-exporter。还没重编的开发版 app 靠它起控制台；下一个大版本删。
    from weexporter_cli import main

    if __name__ == "__main__":
        main()
    ```

- [ ] **Step 4: 跑测试，确认通过**
  Run（test_console 要 3 分钟左右，放后台）：`cd tests && O=$(mktemp) && ../.venv/bin/python -u test_console.py > "$O" 2>&1; grep -cE '^FAIL ' "$O"; tail -1 "$O"` 和 `../.venv/bin/python test_destinations.py | tail -1`
  Expected: `0`、`FAILS: 0`、`FAILS: 0`

- [ ] **Step 5: 检查点**（不提交）
  Run: `git status --short`
  Expected: 三条 `R`（改名）、新文件 `?? wechat-cli-upload`，其余是 `M`

---

### Task 2: 开发版配置目录改成 `~/.config/we-exporter/`，旧目录回退

**Files:**
- Modify: `weexporter_cli.py:293-298`（`default_config`）
- Test: `tests/test_console.py`（新加一节「设置文件位置」；改 `:2713`）

**Interfaces:**
- Consumes: Task 1 的 `weexporter_cli`
- Produces: `weexporter_cli.default_config() -> Path`，签名不变

- [ ] **Step 1: 写测试（先红）**
  - `:2713` 改成 `store = home / "cfg" / "we-exporter" / "links-before" / "群C.md"`
  - 在「链接导出」一节之前加「设置文件位置」一节。每条都只改 `os.environ` 里的 `HOME` / `XDG_CONFIG_HOME`，跑完原样还原，然后调 `weexporter_cli.default_config()`。每条用一个新的临时家目录 `H`，记 `b = H/".config"`、`new = b/"we-exporter"/"config.json"`、`old = b/"wechat-cli-upload"/"config.json"`、`local = Path(PROJ)/".local"/"config.json"`：
    1. 新旧都有 config.json，XDG=b → `new`：`check("设置文件：新目录有 config.json 就用新目录", got == new, got)`
    2. 只有旧的，XDG=b → `old`：`check("设置文件：只有旧目录有 config.json 就继续用旧目录（不搬数据）", got == old, got)`
    3. 都没有，XDG=b → `new`：`check("设置文件：都没有、设了 XDG 时用新目录", got == new, got)`
    4. 都没有，删掉 XDG、HOME=H → `local`：`check("设置文件：都没有、没设 XDG 时用项目里的 .local", got == local, got)`
    5. 新目录在、里面只有 `links-before/` 没有 config.json，旧目录有 config.json，XDG=b → `old`：`check("设置文件：新目录在但没有 config.json 时仍用旧目录", got == old, got)`
    6. 只有旧的，删掉 XDG、HOME=H（`~/.config` 就是 b）→ `old`：`check("设置文件：没设 XDG 时也认 ~/.config 下的旧目录", got == old, got)`

- [ ] **Step 2: 跑测试，确认失败**
  Run: `cd tests && ../.venv/bin/python -u test_console.py 2>&1 | grep -E '^FAIL .*设置文件|^FAIL .*脚本：--before'`
  Expected: 恰好情况 1、3 和 `:2713` 那条 FAIL（现在的代码只认旧目录名；2、4、5、6 现在就过，是防回退的）

- [ ] **Step 3: 实现 `default_config() -> Path`**
  按 spec 第 5 节的顺序：`base = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")`；① `base/"we-exporter"/"config.json"` 是文件就返回它；② `base/"wechat-cli-upload"/"config.json"` 是文件就返回它；③ 设了 `XDG_CONFIG_HOME`（非空）返回 ①的路径；④ 否则返回 `Path(__file__).resolve().parent / ".local" / "config.json"`。docstring 补一句「旧目录 wechat-cli-upload 有设置时继续用它，不搬数据」。

- [ ] **Step 4: 跑测试，确认通过**
  Run: `cd tests && O=$(mktemp) && ../.venv/bin/python -u test_console.py > "$O" 2>&1; grep -cE '^FAIL ' "$O"; tail -1 "$O"`
  Expected: `0`、`FAILS: 0`

- [ ] **Step 5: 检查点**（不提交）`git diff --stat`，只多了 `weexporter_cli.py` 和 `tests/test_console.py`

---

### Task 3: 打包脚本和菜单栏 app 跟上新名字

**Files:**
- Modify: `scripts/build_bundle.sh:25-26,48`、`scripts/build_release.sh:147,170`、`app/WechatMonitor.swift:1,52,86,98,327`、`app/build.sh:36,46`

**Interfaces:**
- Consumes: Task 1 的 `we-exporter`、`weexporter_cli.py`、`weexporter_web.py`

- [ ] **Step 1: 改打包脚本**
  - `build_bundle.sh:25` 白名单里 `wechat-cli-upload` → `we-exporter`；`:26` 里 `wechat_cli.py` → `weexporter_cli.py`、`wechat_cli_web.py` → `weexporter_web.py`；`:48` 的 `chmod 755` 里 `wechat-cli-upload` → `we-exporter`。旧壳**不进**白名单。
  - `build_release.sh:147` 里 `"$W/stage/wechat-cli-upload"` → `"$W/stage/we-exporter"`；`:170` 自检里 `import wechat_keys, wechat_setup, wechat_cli_web` → `import wechat_keys, wechat_setup, weexporter_web`

- [ ] **Step 2: 改 Swift 和 app/build.sh**
  - `WechatMonitor.swift` 五处 `wechat-cli-upload` → `we-exporter`（第 1 行注释、`releaseProject()` 的存在检查、发行版和开发版起控制台的 `arguments`、`WCProjectDir` 的存在检查）
  - `app/build.sh:36` → `CFBundleIdentifier="io.github.ray-hola.weexporter.dev"`
  - `app/build.sh:46` 换成按新旧两个 id 各退一次、只退正在跑的（`is running` 不会把没开的 app 拉起来）：
    ```bash
    if pgrep -xq WechatMonitor; then
      for id in io.github.ray-hola.weexporter.dev local.wechat-cli.monitor; do
        osascript -e "if application id \"$id\" is running then tell application id \"$id\" to quit" >/dev/null 2>&1 || true
      done
    fi
    ```

- [ ] **Step 3: 验证（不编 app、不打发行版）**
  - `T=$(mktemp -d)/stage && bash scripts/build_bundle.sh --stage "$T"` → 打印「白名单 + 去敏扫描通过」
  - `ls "$T"` 里有 `we-exporter`、`weexporter_cli.py`、`weexporter_web.py`，没有 `wechat-cli-upload`、`wechat_cli.py`、`wechat_cli_web.py`
  - `.venv/bin/python "$T/we-exporter" --help` 退出码 0，输出里有 `web` 和 `configure`
  - `.venv/bin/python -I -B -c "import sys; sys.path.insert(0, '$T'); import wechat_keys, wechat_setup, weexporter_web"` 退出码 0
  - `xcrun swiftc -typecheck -sdk /Library/Developer/CommandLineTools/SDKs/MacOSX26.5.sdk -parse-as-library -target arm64-apple-macosx13.0 app/WechatMonitor.swift; echo $?` → `0`
  - `bash -n app/build.sh && bash -n scripts/build_release.sh && bash -n scripts/build_bundle.sh` → 无输出

- [ ] **Step 4: 检查点**（不提交）`git diff --stat` 只多了这四个文件

---

### Task 4: 文档 + 收尾闸

**Files:**
- Modify: `README.md:7,443,454,459`、`docs/protocol.md:145`

- [ ] **Step 1: 改文档**
  - `README.md:7` 删掉「；本地文件夹仍叫 `wechat-cli`」这半句（仓库旧名那半句保留）
  - `:443` → `` - `we-exporter`：控制台入口（`web` 子命令起网页端）；旧名 `wechat-cli-upload` 暂留一版，转发到它。 ``
  - `:454` 的 `wechat_cli_web.py` → `weexporter_web.py`
  - `:459` → `` - `weexporter_cli.py`：命令行入口（`we-exporter`），以及前哨链接网关的请求、keychain 等（被 `wechat_destinations` 复用）。 ``
  - 在 README 讲从源码运行的地方补一句：开发版设置文件默认在项目的 `.local/`；设了 `XDG_CONFIG_HOME` 时在 `$XDG_CONFIG_HOME/we-exporter/`；以前用过 `~/.config/wechat-cli-upload/` 的照旧用它
  - `docs/protocol.md:145` 的 `wechat_cli.py` → `weexporter_cli.py`

- [ ] **Step 2: grep 闸**
  Run: `git grep -n -I -E 'wechat-cli-upload|wechat_cli_web|local\.wechat-cli\.monitor|import wechat_cli( |$)|import wechat_cli as|from wechat_cli import|wechat_cli\.py' -- ':!vendor' ':!docs/superpowers'`
  Expected: 只剩这几类，各自有理由：`wechat-cli-upload` 壳本身；`weexporter_cli.py` 里 `default_config` 的旧目录名；`app/build.sh` 退出循环里的旧 id；`wechat_cli_plus.py` 防护注释；`tests/test_console.py` 的旧壳测试、旧目录测试和残留文件测试；`README.md` 的「旧名暂留」一句。多出任何一行都要改掉。

- [ ] **Step 3: 全套测试**（后台跑，约 4 分钟）
  Run: `for t in tests/test_*.py; do printf '%s ' "$t"; .venv/bin/python -u "$t" 2>&1 | tail -1; done`
  Expected: 每行结尾都是 `FAILS: 0`

- [ ] **Step 4: 检查点**（不提交）把 `git status --short` 和测试结果交给 Ray，等他说提交

---

## 合并后 Ray 手动做的（spec 第 6 节）

提交、推送之后再做，先关掉这个会话：退出 app → `mv ~/Desktop/Tools/wechat-cli ~/Desktop/Tools/WeExporter` → 新文件夹里 `./install.sh` 重建 `.venv` → `app/build.sh` 重编开发版 app，重新给完全磁盘访问权限、允许通知，系统设置里删掉旧的那条 → 在新路径重开 Claude Code。之后更新记忆里写着 `Tools/wechat-cli` 的路径。
