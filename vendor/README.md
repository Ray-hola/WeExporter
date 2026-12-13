# vendor/wechat-cli-0.2.4

wechat-cli 0.2.4 的原样源码，没有改动。`install.sh` 会把它装进项目的 `.venv`。
卡片消息的增强格式化在项目根目录的 `wechat_cli_plus.py` 里，运行时替换，不动这里的文件。

- 来源：<https://github.com/huohuoer/wechat-cli>，提交 `a3789232d4f79bf0b30634d9dadbce71e4acd601`（2026-04-06）。npm 包 `@canghe_ai/wechat-cli` 标注的仓库 freestylefly/wechat-cli 已无法访问；这份源码里的 `npm/wechat-cli/package.json` 就是 `@canghe_ai/wechat-cli` 0.2.4。
- 下载的源码包 sha256：`db71e5e63120f81f20b2a30eba6f9f25fc9e04f87a340bf7920a36a8f306c27d`
- 许可证：Apache-2.0，见本目录 `LICENSE`。

打包前检查过：

- Python 代码不联网。
- macOS 上提取密钥时会调用 `codesign` 和随附的 `wechat_cli/bin/find_all_keys_macos.arm64`。这个程序的 C 源码在同一目录，它只读取本机微信进程的内存、调用 `pgrep`，不联网。上游没有附 Intel 版，`install.sh` 在 Intel Mac 上会用 C 源码现场编译。
- `wechat-cli init` 需要 sudo。macOS 不允许读取微信进程内存时，它会给 `/Applications/WeChat.app` 重新签名，加上调试权限（保留微信原有权限）。微信自动更新后可能需要重新运行 `init.sh`。
