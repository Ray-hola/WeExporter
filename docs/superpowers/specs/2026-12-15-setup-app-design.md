# 下载即用的 app 与设置向导 — 设计

日期：2026-12-15（台北）· 状态：待 Ray 审阅

## 1. 背景

同事的 Mac（macOS 15.6.1，Apple 芯片，微信 4.1.11 → 4.2.1）照 README 装 WeExporter，卡在四处（那台机器上的 UPDATE 记录，不进仓库）：

1. **微信版本过低**：4.1.11 被腾讯服务端要求升级，手动升到 4.2.1。升级会把重签过的签名换回腾讯官方签名。
2. **App 管理挡住重签**：对 `/Applications/WeChat.app` 跑 `codesign` 报 `Operation not permitted`，加 `sudo` 也一样，要在「隐私与安全性 → App 管理」里给发起的程序开权限。控制台只显示错误的最后一行，这个原因用户看不到。
3. **上游手动重签提示写错**：自动重签失败后，wechat-cli 0.2.4 打印的手动命令 `codesign -d --entitlements wechat_ent.plist …` 写出的是旧文本格式，PlistBuddy 和 `codesign --entitlements` 都不认。上游自动重签那条路本身用的是对的写法。
4. **提到 0 个密钥（未解决）**：重签后扫描器拿到了微信的 task port，但一个密钥也没找到。本机微信 4.2.0 在 12-09 第一次提取也是 0 个（`~/.wechat-cli/all_keys.json.bak-20261209-031147` 是 `{}`），约一小时后再提得到 18 个；那台机器又是刚登录、数据只有 12 MB，所以可能只是密钥还没进内存，也可能是 4.2.1 改了。

Ray 12-15 定：

- 做成**下载即用的 app**：不用终端，向导包办从权限到提取密钥的每一步，失败给完整原因。
- **不开 Apple Developer 账号，先用 ad-hoc 签名**。
- 安装包发在 **WeExporter 仓库的 GitHub Release**（仓库已公开）。
- 微信版本落后时**一键更新**。
- 做法 **A**：现在的菜单栏 app 变成可下载的 app，内置 Python；向导是控制台「开始之前」那页扩出来的网页，显示在 app 的窗口里。

## 2. 目标和不做的

目标：

1. 没装过 Python、没开过终端的人：下载 zip → 拖进「应用程序」→ 按向导点完 → 收件箱开始收消息。
2. 每一步失败都说清原因和下一步，能展开完整输出，能一键复制去敏的诊断报告发给 Ray。
3. 微信比腾讯官网版本旧时一键更新；安装包每项校验都过了才动旧微信。
4. Apple 芯片和 Intel 用同一个下载。

不做：

- 微信 4.2.1 若真改了密钥在内存里的形态，换提取方法（等同事那台复测，单独调查）。
- Developer ID 签名和公证；app 自己下载安装新版本。
- 图片密钥、元宝登录挪进向导（留在「设置」）。
- 开发用法不变：`install.sh`、`start.sh`、`app/build.sh` 照旧，Ray 这台继续用项目文件夹加现在的菜单栏 app。

## 3. 用户看到的

### 3.1 下载和第一次打开

- Release 资产：`WeExporter-<版本>.zip`（里面是 `微信监控转发.app`）和 `WeExporter-<版本>.zip.sha256`。资产名用英文：GitHub 会改掉文件名里的非 ASCII 字符。
- Release 说明写首次打开：解压 → 拖进「应用程序」→ 双击被拦 → 系统设置 → 隐私与安全性 → 「仍要打开」→ 输密码。配一张「仍要打开」位置的截图（发版时在本机截）。
- 从「下载」里直接双击的 app，macOS 会把它放到一个临时只读位置运行（路径含 `/AppTranslocation/`）。这时向导第一屏只说一件事：先把 app 拖进「应用程序」再打开。

### 3.2 向导

第一次打开时 app 的窗口直接是向导：一列步骤，每步一个状态、一句为什么需要、一个按钮。打开就把所有检查跑一遍；只有点按钮才会改东西。

| # | 步骤 | 怎么算通过 | 没通过时 |
|---|---|---|---|
| 1 | 完全磁盘访问权限 | 能列出 `~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files` | 按钮打开系统设置的「完全磁盘访问权限」页 |
| 2 | App 管理权限 | 事先查不了。重签或更新成功过一次就算通过；之前显示「未确认」；因它失败时变红 | 按钮打开「App 管理」页；提示若弹出「"微信监控转发"想要修改其他 App」点允许 |
| 3 | 微信 | 已安装，且版本不低于腾讯官网版本 | 没装：「一键安装」，不装完不能往下走。比官网旧：显示两边的版本号和「一键更新」（第 5.6 节），不挡后面的步骤（微信自己报「版本过低」登录不上时，用户自然会点）。查不到官网版本：显示「查不到腾讯最新版本」和官网链接，也不挡 |
| 4 | 重新签名微信 | 微信的 entitlements 里有 `get-task-allow` | 「重新签名」（第 5.3 节）。已有能用的密钥时没签不算红，显示「以后提取密钥时再签」 |
| 5 | 打开并登录微信 | 微信在运行，且能找到当前账号的 `db_storage`、这次启动后有写入 | 「打开微信」，提示扫码登录。已有能用的密钥时显示「不需要」（读消息不用微信开着） |
| 6 | 提取数据库密钥 | `~/.wechat-cli/all_keys.json` 里至少 1 个密钥 | 「提取密钥」；0 个时显示可能的原因和「再试一次」（第 6.2 节） |
| 7 | 读到消息 | 读一次会话列表成功 | 失败原因按第 6.2 节；通过后出现「开始使用」 |

状态只有这几种：通过 / 进行中 / 需要你操作 / 失败 / 未确认 / 不需要。第 1、6、7 步通过，就算设置完成，「开始使用」进收件箱：有了能用的密钥，读消息就不再需要微信开着或重签过。这时第 2 步可以是未确认，第 3 步可以是「比官网旧」，第 4 步是「以后提取密钥时再签」，第 5 步是「不需要」。设置完成过一次之后，第 1、6、7 步里有一步不通过，就算「需要处理」（见下）。

之后：

- 「设置 → 微信数据」里有「打开设置向导」，随时回到向导、重跑全部检查（原来的「重新提取密钥」换成它）。
- 某项检查从通过变成失败时（装了新版本 app、权限没了；换了账号、读不出来），菜单栏图标提示，打开窗口直接到向导。

### 3.3 失败时

失败的步骤显示一句话原因和下一步，下面有「展开详情」（这一次运行的完整输出）和「复制诊断报告」。原因怎么认、报告里有什么见第 6 节。

## 4. app 的构成

### 4.1 包里有什么

| 位置 | 内容 |
|---|---|
| `Contents/MacOS/WechatMonitor` | 菜单栏程序（现有 Swift app），arm64 + x86_64 合成一个 |
| `Contents/Resources/python/` | python.org 的 Python 3.15（universal2），改成在包里能跑；site-packages 里装好 wechat-cli 0.2.4（来自 `vendor/`）和依赖 |
| `Contents/Resources/project/` | WeExporter 的 Python 文件、`web/`；wechat-cli 包里的密钥扫描器 `find_all_keys_macos.arm64` 和 `.x86_64` 都从 `.c` 源码编出来 |

依赖按版本和哈希钉死：click、pycryptodome、zstandard、cffi、pycparser、silk-python。PyPI 上这几个在 cp315 都有 arm64 和 x86_64 的轮子（pycryptodome、silk-python 有 universal2；zstandard、cffi 是分开的两份，构建时用 `lipo` 合成一份）。

### 4.2 数据放哪

- 设置、收件箱、发件流、监控状态等：`~/Library/Application Support/WeExporter/`。app 起控制台时把设置文件路径指到这里，代码本来就把这些都放在设置文件旁边。
- 密钥、图片密钥、元宝 cookie：仍在 `~/.wechat-cli/`（wechat-cli 写死的位置），和开发版共用。
- 设置向导的运行日志：`~/Library/Application Support/WeExporter/setup-log/`。
- 包本身不写：Python 不往包里写缓存（`PYTHONDONTWRITEBYTECODE=1`，`.pyc` 在构建时预编好），否则签名会坏。

### 4.3 怎么起

- Swift：包里有 `Contents/Resources/project/wechat-cli-upload` 就是发行版，用包内的 Python 和项目文件起控制台，带上第 4.2 节的设置路径，`PATH` 前加包内 `python/bin`；否则照旧读 `Info.plist` 的 `WCProjectDir`（开发版）。
- 发行版的 bundle ID 是 `io.github.ray-hola.weexporter`，名字仍叫「微信监控转发」；开发版仍是 `local.wechat-cli.monitor`，权限和登录项互不干扰。两个都用 8765 端口，同时开时后开的那个控制台起不来，菜单里显示原因。
- Python：`wechat_pipeline.wechat_cli_bin` / `cli_argv` / `voice_ready` 现在只认项目里的 `.venv`，改成也认包内 Python。发行版里 wechat-cli 一律用 `<包内 python> wechat_cli_plus.py` 调，提取密钥用 `<包内 python> -m wechat_cli.main init --force`；不用 pip 生成的 `wechat-cli` 入口脚本（里面写死了构建机上的路径）。

### 4.4 发版：`scripts/build_release.sh <版本>`

在 Ray 的 Mac 上跑，依次：

1. 下载钉死版本的 python.org 安装包，核对 sha256 和 Python Software Foundation 的签名（`pkgutil --check-signature`），取出 framework；把所有写死 `/Library/Frameworks/Python.framework` 的加载路径改成相对路径，用 `otool -L` 检查一条都不剩。
2. 按钉死的版本和哈希装依赖：arm64、x86_64 各装一份，逐个 Mach-O 文件用 `lipo` 合并；wechat-cli 从 `vendor/` 装（`--no-deps`）。
3. Swift 程序和密钥扫描器各编 arm64、x86_64。
4. 项目文件按白名单复制（沿用 `build_bundle.sh` 的白名单和敏感信息扫描，扫到就停）；`compileall` 预编 `.pyc`。
5. 由里到外逐个 ad-hoc 签名（每个 Mach-O、再整个 app），然后 `codesign --verify --deep --strict`。
6. 自检：包内 Python 在两种架构下（Intel 用 Rosetta）都能 import wechat_cli、Crypto、zstandard、pysilk，跑得起 `-m wechat_cli.main --help`；扫描器两份都能执行。任何一项失败就不出包。
7. `ditto -c -k --keepParent` 出 zip，写 `.sha256`。

版本号来自仓库根目录新加的 `VERSION` 文件，写进 `CFBundleShortVersionString`，tag 为 `v<版本>`。上传 GitHub Release（`gh release create`）是单独一步，Ray 说发才发。

### 4.5 新版本提示

控制台每天问一次 `https://api.github.com/repos/Ray-hola/WeExporter/releases/latest`，比 `VERSION` 新就在菜单和「设置」里显示「有新版本 x.y.z」，链到 Release 页。不自动下载安装。装上新版本后权限会掉（ad-hoc 签名按每次构建认），向导会发现并带着重新授权。

## 5. 重签和一键更新

### 5.1 要密码的步骤

每个要管理员权限的动作（重签、替换微信、提取密钥）都跑一个随 app 带的固定脚本，经 `osascript … with administrator privileges` 弹系统密码框，密码框里写明这次要密码做什么。脚本参数只有固定的路径，不拼用户输入。完整输出和退出码写进这一次运行的日志（第 6.1 节）。

### 5.2 App 管理

macOS 把「修改其他 App」记在要密码的那个 app 头上，所以向导让用户给「微信监控转发」开 App 管理，不是终端。重签或更新的输出里有 `Operation not permitted` 且对象是 `WeChat.app` 时，第 2 步变红，说明原因，按钮打开「App 管理」页（`x-apple.systempreferences:com.apple.preference.security?Privacy_AppBundles`）。

### 5.3 重签（自己做，不走上游的自动重签）

1. 微信必须先退出（第 5.4 节）。
2. 脚本读微信现有 entitlements 的 XML（`codesign -d --entitlements - --xml`），加上 `com.apple.security.get-task-allow = true`，`codesign --force --sign - --entitlements <文件> /Applications/WeChat.app`（只签最外层，和本机成功过的上游做法一样，不加 `--deep`）。
3. 签完检查：entitlements 里有 `get-task-allow`，`codesign --verify` 通过。日志里同时记下重签前微信的版本、签名是腾讯的还是 ad-hoc。
4. 提取密钥仍用 wechat-cli 的 `init --force`，但只在重签核对通过之后跑。

重签只在要从微信内存里读东西（提数据库密钥、图片密钥）时才需要。微信自己更新后，已有的密钥照样能用，第 4 步只显示「以后提取密钥时再签」。

### 5.4 退出和打开微信

- 退出：菜单栏 app 用 `NSRunningApplication` 让微信正常退出（等同 ⌘Q），不用 AppleScript 控制微信，免得再弹「自动化」权限（实现时实测确认不弹）。10 秒还在跑，就请用户自己退出，不强杀。在浏览器里开控制台（开发用，没有 app 桥）时退回用 `osascript` 让微信退出。
- 打开：`open -b com.tencent.xinWeChat`。

### 5.5 腾讯官网版本

微信 4.2 没有能直接读的更新源（包里没有 Sparkle），版本从官网 Mac 页面读：`https://mac.weixin.qq.com/` 里有下载链接 `https://dldir1v6.qq.com/weixin/Universal/Mac/WeChatMac_<版本>.dmg`（12-15 是 4.2.1，服务器报大小 523,594,295 字节，不用下载就能拿到）。取链接里的版本号，按数字逐段和已装的 `CFBundleShortVersionString` 比（4.10 > 4.9）。向导运行时查一次，之后每天一次。页面读不到或找不到这种链接，就显示「查不到腾讯最新版本」和官网链接，不挡设置。

### 5.6 一键更新 / 安装

1. 确认框：会退出微信、要下载约 500 MB。
2. 下载到 `~/Library/Application Support/WeExporter/downloads/`，页面显示进度。
3. 动旧微信之前逐项校验，任一项不过就停，说明是哪一项，删掉下载，旧微信不动：
   - 大小和服务器报的一样；
   - 只读挂载（`hdiutil attach -nobrowse -readonly`）后里面的 `WeChat.app`：bundle ID 是 `com.tencent.xinWeChat`，版本和链接里的一样；
   - `codesign --verify --deep --strict` 通过，Team ID 是腾讯的 `5A4RE8SF68`（从本机微信里没被重签、仍是腾讯签名的 `Frameworks/wechat.dylib` 等读出）；
   - `spctl --assess --type execute` 认它是公证过的。
4. 退出微信（第 5.4 节）；管理员脚本把新的 `WeChat.app` 复制进「应用程序」，旧的移进废纸篓（不删，能找回）；卸载安装包，删掉下载。
5. 打开微信。聊天记录和登录信息不在 `WeChat.app` 里，不受影响。新微信是腾讯签名，第 4 步回到「需要重签」或「以后提取密钥时再签」。

没装微信时走同一流程，跳过第 4 步里的旧微信。微信自带更新器留下的 `WeChat.appdownload` 不动。

## 6. 失败、日志和诊断报告

### 6.1 日志

每一步的每次运行写一份日志：开始、结束时间（台北时间，和全项目一样）、跑了什么（主目录写成 `~`）、退出码、完整输出。只留最近 50 份。

### 6.2 原因对照表

按输出里的特征认出原因，给一句话和下一步；特征取自同事那台和本机的真实输出：

| 输出里的特征 | 向导说的 |
|---|---|
| `-128` | 你在密码框点了取消 |
| `Operation not permitted`，对象是 `WeChat.app` | App 管理没开（第 5.2 节） |
| `task_for_pid` | 微信没重签，或重签后没有完全退出再打开 |
| 提到 0 个密钥（`all_keys.json` 是 `{}`，或扫描器报 0 个） | 刚登录时密钥可能还没进内存：正常用半小时、点开几个聊天，再「再试一次」。第二次还是 0 个：说明这个微信版本可能还不支持，请复制诊断报告发给 Ray |
| 提取后 `无法解密` | 密钥是别的账号的，或微信换了账号登录：重新提取 |
| 列不出微信数据目录（`PermissionError`） | 完全磁盘访问权限没开 |
| 下载、网络、安装包校验失败 | 哪一项失败，旧微信没动 |
| 都对不上 | 「没认出来的错误」，显示最后几行 |

代码里记一份「已验证能提取密钥的微信版本」（现在只有 4.2.0）。0 个密钥的提示和诊断报告里写出当前版本在不在里面。

### 6.3 诊断报告

「复制诊断报告」复制一段文字，用户可以直接贴进微信发给 Ray。内容：app 版本、macOS 版本、芯片；微信版本和签名状态（腾讯 / ad-hoc / 带 `get-task-allow`）；各权限状态；每一步的状态和最近一次日志。

复制前去敏：

- `wxid_…`、账号文件夹名 → 遮掉；
- 主目录、用户名 → `~`；
- 32 个以上连续十六进制字符（密钥、salt）→ `<hex>`；
- 邮箱 → 遮掉。

去敏后再整段扫一遍，还有命中的行整行删掉。报告里不会有聊天内容、联系人名字或密钥。

## 7. 控制台接口

沿用现有的 Host / Origin / CSRF 校验。

- `GET /api/setup`：步骤列表 `[{key, state, summary, detail, action, run_id}]`，加上 app 版本和最新版本、微信版本 / 官网版本 / 签名状态、是否在临时只读位置运行。
- `POST /api/setup-run {step, action}`：起一次运行（后台线程），回 `run_id`；同时只跑一个；下载带进度 `{done, total}`，在 `GET /api/setup` 里看。
- `GET /api/setup-log?run=<id>`：这次运行的完整日志（主目录已换成 `~`）。
- `GET /api/setup-report`：去敏后的诊断报告。
- `/api/state` 里的 `setup.state` 保留现有取值（`ready` 等），其余页面照旧按它判断。

## 8. 测试

照现有规矩：临时 HOME 和配置目录；测试不碰真的 `~/.wechat-cli`、钥匙串、`/Applications/WeChat.app`，不跑真的 sudo。

- `tests/test_setup.py`（新）：
  - 每项检查用假的东西跑：假的 WeChat.app（带 Info.plist）、替身 `codesign` / `hdiutil` / `spctl` / `osascript`、存下来的官网页面；
  - 原因对照表用同事那台和本机的真实输出测（`Operation not permitted`、0 个密钥、`-128`、`task_for_pid`…）；
  - 去敏：wxid、主目录、密钥、邮箱一个都不能留下；
  - 版本比较：4.1.11 < 4.2.1，4.2.0 < 4.2.1，4.10 > 4.9；
  - 更新：ad-hoc 签名的假安装包必须被拒，旧的假 WeChat.app 原样不动；
  - 日志只留 50 份；同时只跑一个运行。
- 腾讯正式安装包能通过校验：实现时手工跑一次，只下载、只校验，不安装。
- 页面：沿用 Playwright 测试页，测向导的主要状态（全通过、一步失败展开详情、0 个密钥再试一次、在临时只读位置运行），浅色、深色、窄屏。`tests/test_console.py` 补新接口。
- 发版脚本：第 4.4 节第 6 步的自检和 `codesign --verify --deep --strict`。
- 真机：端到端在同事那台（就是出问题的那台）测。不在 Ray 这台跑一键更新，会把正在用的微信 4.2.0 换掉。

## 9. 风险和待确认

- **4.2.1 提不出密钥**：如果同事那台用一阵再试仍是 0 个，向导能把原因说清、把报告带回来，但装不完；要另开调查换提取方法。
- **Python 搬进包里**：python.org 的 framework 不是为挪位置做的，靠第 4.4 节第 1 步改路径；自检不过就不出包。
- **退出微信会不会弹「自动化」权限**：实现时在本机实测；会弹就在向导里说明。
- **腾讯正式安装包能不能过全部校验**：Team ID 已从本机读出；`spctl` 认不认公证要拿真的 4.2.1 安装包跑一次校验（只校验不安装），Ray 在场时做。
- **官网页面改版**：版本检查失效，只显示「查不到」，不影响其他步骤。
