# 改名 WeExporter：只改身份层（方案 A）

日期：2026-12-15　状态：待 Ray 审阅

## 1. 为什么改

- 产品内核早已不是 wechat-cli。上游 wechat-cli 0.2.4（`vendor/wechat-cli-0.2.4`）现在只是**读库器**一个零件：解密数据库、查会话和历史，由 `wechat_cli_plus.py` 包一层调用。监控组、收件箱、发件流、一键提取历史、目的地和协议、设置向导、媒体解密、控制台、菜单栏 app 都是本项目的；4.2.x 提密钥也已改走 weflow，不用 `wechat-cli init`。
- 对外已经叫 WeExporter（仓库 `Ray-hola/WeExporter`、Release、发行版 bundle id `io.github.ray-hola.weexporter`、数据目录 `~/Library/Application Support/WeExporter`、推送的 User-Agent），里面的命令、入口模块、开发版配置还叫 wechat-cli，两套名字混着用。
- 实际隐患：根目录 `wechat_cli.py` 和上游包 `wechat_cli` 同名。`wechat_cli_plus.py` 只能先把项目根挤出 `sys.path` 才导得到上游包。

## 2. 目标与非目标

目标：本项目自己的名字统一成 WeExporter，命令叫 `we-exporter`；消掉同名冲突；已经装好的开发版 app 和老命令在过渡期内照常能用。

非目标（这次不动）：
- 22 个 `wechat_*.py` 领域模块的名字和目录结构（按层收进包是方案 B，以后单独做）。
- app 显示名「微信监控转发」、日志 `~/Library/Logs/微信监控转发.log`、Info.plist 内部键 `WCProjectDir` / `WCPython`。
- `api/`（18766 REST API，`~/wechat-monitor` 运行副本里还在跑）和 `hook/`：控制台和 app 不调用它们，留不留另定。
- 历史设计文档（`docs/superpowers/` 里已有的 spec / plan）不改写。
- 版本号：发下一版时再定（发行版用户不受这次改名影响，见第 5 节）。

## 3. 改名对照

| 原来 | 改成 | 说明 |
|---|---|---|
| 命令 `wechat-cli-upload` | `we-exporter` | 子命令不变（`web`、`configure`、`upload`、`watch`、`status`） |
| `wechat_cli.py` | `weexporter_cli.py` | 前哨网关客户端 + 命令行入口，内容不拆；`wechat_destinations` 改成 `import weexporter_cli as gateway` |
| `wechat_cli_web.py` | `weexporter_web.py` | 本机 HTTP 控制台 |
| 开发版默认配置目录 `~/.config/wechat-cli-upload/` | `~/.config/we-exporter/` | 只在设了 `XDG_CONFIG_HOME` 或该目录里已有 config.json 时才用；否则照旧用项目里的 `.local/` |
| 开发版 bundle id `local.wechat-cli.monitor` | `io.github.ray-hola.weexporter.dev` | 和发行版同一命名空间，加 `.dev` 以便两者能同时装 |
| 本地文件夹 `Tools/wechat-cli` | `Tools/WeExporter` | 最后一步，Ray 手动做（第 6 节） |

另外：`start.sh`、`scripts/build_bundle.sh` 白名单、`scripts/build_release.sh`（复制清单和自检里的 import）、`app/WechatMonitor.swift`（找入口、起控制台）、`app/build.sh`、README、`docs/protocol.md` 里提到旧名的地方跟着改。

## 4. 不改的名字和原因

| 名字 | 属于 | 为什么不改 |
|---|---|---|
| `vendor/wechat-cli-0.2.4`、包 `wechat_cli`、`python -m wechat_cli.main` | 上游 | 改了就是 fork 上游 |
| `~/.wechat-cli/`（all_keys.json、config.json、图片密钥、元宝登录） | 上游的状态目录 | 读库器从这里读密钥；用户已有的密钥都在这 |
| `wechat_cli_plus.py` | 上游 + 本项目的补丁 | 名字准确 |
| `WECHAT_CLI_BIN`、`WECHAT_CLI_CONFIG` | 指向上游程序 / 上游配置 | 名字准确（更正上一轮「环境变量对齐」的说法） |
| `WECHAT_PLUS_*`、`WECHAT_MONITOR_*`、`QIANSHAO_WECHAT_UPLOAD_TOKEN` | 补丁开关 / app 测试开关 / 前哨口令 | 开发用的内部开关，改了只多兼容代码 |
| 消息格式 `wechat-message/1`、webhook 头 `X-Wechat-Signature` | 对外合约 | WeImporter-qianshao 和各 webhook 接收端在用；它们说的是「微信消息」，不是工具名 |

## 5. 兼容与迁移

- **旧命令留一版**：`wechat-cli-upload` 保留成两行的转发壳（`from weexporter_cli import main`），不打提示、行为和 `we-exporter` 完全一样，下一个大版本删。它主要保的是 Ray 手上**还没重编的开发版 app**：旧 app 认 `wechat-cli-upload` 起控制台，重编会丢完全磁盘访问权限，所以不能逼着当天就重编。
- **新 Swift 只认 `we-exporter`**：重编后的 app 找 `we-exporter`，发行版包里也只放 `we-exporter`（不带旧壳）。
- **配置目录**：查找顺序是 ① 新目录 `~/.config/we-exporter/config.json` 存在就用它；② 否则旧目录 `~/.config/wechat-cli-upload/config.json` 存在就继续用旧目录（不搬数据，收件箱、发件流都在 config 旁边）；③ 否则设了 `XDG_CONFIG_HOME` 用新目录；④ 否则用项目里的 `.local/config.json`。Ray 现在走的是 ④，不受影响。
- **app/build.sh**：重编前要按旧、新两个 bundle id 各退一次正在跑的 app。
- **同名防护保留**：`wechat_cli_plus.py` 把项目根挤出 `sys.path` 那行留着，注释改成「防根目录残留旧版 wechat_cli.py 遮住上游包」：老的工作副本或运行副本里可能还躺着旧文件。
- **发行版用户**：项目文件跟着 app 一起发，下一版 app 和新命令一起换；数据目录本来就叫 WeExporter，不用迁移。已发布的 v1.0.0 不受影响。

## 6. 本地文件夹改名（最后一步，Ray 手动）

所有代码改动合进去、测试全绿之后再做，并且要先关掉这个会话（它开在这个文件夹里）：
1. 退出「微信监控转发」（菜单 → 退出，它会停掉自己起的控制台）。
2. `mv ~/Desktop/Tools/wechat-cli ~/Desktop/Tools/WeExporter`
3. 重建 `.venv`：在新文件夹里运行 `./install.sh`。`.venv/bin/` 里的脚本写死了旧路径（如 `#!/Users/ray/Desktop/Tools/wechat-cli/.venv/bin/python3.15`），不重建就跑不起来。
4. `app/build.sh` 重编开发版 app（会写入新的项目路径和新 bundle id），再重新给完全磁盘访问权限、允许通知、按设置重新打开「登录时打开」。系统设置里如果还剩一条旧的「微信监控转发」，删掉。
5. 在新路径重新打开 Claude Code 会话。

不受影响：`.local/` 里的数据跟着文件夹走；`~/.wechat-cli/` 密钥不动；`~/wechat-monitor` 运行副本和它的 launchd 任务是另一份拷贝；Claude 的记忆目录按上一级 `Tools` 记，不变（记忆里写的路径会顺手更新）。

## 7. 验证

- 全套测试照旧全绿。
- 新增或调整的测试：`we-exporter web` 能起；旧壳 `wechat-cli-upload` 能起；配置目录四种情况各挑到对的目录；`wechat_destinations` 走新模块时前哨网关的请求照旧。
- `scripts/build_bundle.sh --stage` 通过（白名单里有 `we-exporter`，没有 `wechat-cli-upload`、`wechat_cli.py`、`wechat_cli_web.py`）；发行版自检的 import 换成 `weexporter_web`。
- 收尾 grep 闸：除了旧壳本身、第 5 节的兼容代码、历史设计文档和这份 spec，代码里不再出现 `wechat-cli-upload`、`wechat_cli_web`、`import wechat_cli as` / `from wechat_cli import`（指本项目根模块时）和 `local.wechat-cli.monitor`。
- 端到端打包留到下一次正式发版（`scripts/build_release.sh <新版本>`）时一起验证。这次不重打 1.0.0，免得本地 `dist/` 和已发布的附件对不上。
