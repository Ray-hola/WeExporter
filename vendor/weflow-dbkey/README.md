# vendor/weflow-dbkey

微信 4.1.8 之后库密钥不再以明文常驻内存（4.2.x 上 wechat-cli 0.2.4 自带扫描器必然 0 命中）。
这里放的是 weflow-cli 的「异或掩码 blob」扫描器，在 4.2.x 上仍能取到密钥（本机 2026-12-09 在
4.2.0 上实测拿到 18 个库密钥）。项目用 `wechat_keys.py` 以 root 调用它们，再用本目录的
`convert_keys.py` 转成 wechat-cli 要的 `all_keys.json`。

## weflow-cli 原样源码（MIT）

以下四个文件是 weflow-cli 的原样源码，没有改动：

- `macos_dbkey_scan.py` —— 扫描主程序：定位微信进程、本地编译两个 C 探针、用 `sudo` 读进程内存，`--json` 输出 `salt -> key`。
- `_cli.py` —— `macos_dbkey_scan.py` 依赖的 JSON 信封小模块（`from _cli import emit`）。
- `macos_find_blob.c` —— 单库探针：从库首页前 16 字节（salt）反推异或掩码，在内存里找一个密钥 blob。
- `macos_find_blob_multi.c` —— 多库探针：以单库命中的地址为中心，一次匹配多个库的 salt。

- 来源：<https://github.com/zhuobichen/weflow-cli>，提交 `ef57d7684ef42a80b5ed0f58e51003ff2ed242ec`，仓库内路径 `scripts/`。
- 许可证：MIT，见本目录 `LICENSE`（同一提交，原样）。
- 下载后逐个核对的 SHA256：

```
65b0e9c09ed3a39f3fd987a6f7bd592f43d95c3ec27b6bba1ad8c56a9ebd15a0  macos_dbkey_scan.py
fae98befd1769151c6f14e34ec3a3c155a5587120048705dfe22eee95e40d209  _cli.py
2df7ccafcdcb75571327fb74b5a9940282b23239707a88fe5781a033d687ec49  macos_find_blob.c
7168b12ec6187e064bf294b46972b4729628efca555e7104e7bd417b4c33bfe7  macos_find_blob_multi.c
```

打包前检查过（weflow 源码）：

- Python 不联网：`macos_dbkey_scan.py` / `_cli.py` 只 `import` 标准库，调用 `pgrep` / `cc` / `sudo` 和两个本地 C 探针。
- C 探针只用 Mach API（`task_for_pid` / `mach_vm_read_overwrite`）读本机微信进程内存，不联网、不写盘。
- 读别的进程内存需要 `task_for_pid`：macOS 上要么关 SIP，要么把微信 ad-hoc 重签（见设置向导第 2 步）。

## convert_keys.py（本项目，Apache-2.0）

`convert_keys.py` 不是 weflow 的文件，是本项目 2026-12-09 自己写的转换脚本，版权归本项目作者，按
Apache-2.0 发布（许可证见仓库根目录 `LICENSE`）。

- SHA256：`7006cd6fe79077fec55d8813253d13b3be54636c8ba485a676e5ab35cd34b705`
- 只读两类输入：`--in` 的扫描结果 JSON、`--db-dir` 下每个 `.db` 的第一页（前 16 字节当 salt，整页用于
  SQLCipher4 HMAC-SHA512 复核）；只写 `--out` 的 `all_keys.json`（0600，临时文件原子替换）。不联网，不起子进程。
- 任何 stdout/stderr 都不含密钥，只打印库名、数量和「没有密钥的库」。
