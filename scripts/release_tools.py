"""发版用的 Mach-O 小工具：把 python.org 的 framework 改成在包里能跑、合并两种架构、检查成品、排签名顺序。

用法（build_release.sh 调，只用标准库；也要能被 /usr/bin/python3 跑）：
  release_tools.py relocate <root> <prefix>     写死 <prefix> 的加载路径改成 @loader_path 相对路径
  release_tools.py merge <arm_root> <x86_root>   两边同名的单架构 Mach-O 用 lipo 合成一份，写回 arm64 那边
  release_tools.py check <app>                   每个 Mach-O 都有 arm64 + x86_64、不链包外的绝对路径
  release_tools.py sign-order <root>             由里到外列出要签的 Mach-O 和嵌着的 .app，一行一个
  release_tools.py psf-team                      从标准输入读 pkgutil --check-signature 的输出，核对后打印 PSF 的 Team ID
"""
from __future__ import annotations

import os, re, shutil, subprocess, sys
from pathlib import Path

FRAMEWORK = "/Library/Frameworks/Python.framework/"
# Mach-O 文件头魔数：32 位、64 位、多架构（fat），两种字节序
MAGICS = {bytes.fromhex(m) for m in ("feedface", "feedfacf", "cafebabe", "cefaedfe", "cffaedfe", "bebafeca")}
ALLOWED = ("@", "/usr/lib/", "/System/")  # check 放行的加载路径：@ 开头的相对路径和系统库
ARCHS = {"arm64", "x86_64"}
PSF_STATUS = "Status: signed by a developer certificate issued by Apple for distribution"
PSF_SIGNER = re.compile(r"1\. Developer ID Installer: Python Software Foundation \(([A-Z0-9]{10})\)")


def run(*cmd) -> str:
    """跑命令拿 stdout；失败就带着它的报错退出。成功时的 stderr（install_name_tool 说签名会失效之类）不打出来。"""
    r = subprocess.run([str(c) for c in cmd], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"{' '.join(map(str, cmd))} 失败：{(r.stderr or r.stdout).strip()}")
    return r.stdout


def macho_files(root: Path) -> list[Path]:
    """root 下所有 Mach-O：按文件头魔数认，不看扩展名；符号链接不算（免得同一个文件改两遍、签两遍）。"""
    found = []
    for d, _, names in os.walk(root):
        for n in names:
            p = Path(d) / n
            if p.is_symlink() or not p.is_file():
                continue
            with p.open("rb") as f:
                if f.read(4) in MAGICS:
                    found.append(p)
    return sorted(found)


def load_paths(otool_l_output: str) -> list[str]:
    """otool -L 输出里的加载路径，去重保序。不缩进的是文件名那行（多架构时每种架构一行），不算。"""
    paths = []
    for line in otool_l_output.splitlines():
        if not line[:1].isspace():
            continue
        p = line.strip().split(" (compatibility version", 1)[0]
        if p and p not in paths:
            paths.append(p)
    return paths


def framework_refs(otool_l_output: str) -> list[str]:
    """otool -L 输出里以 /Library/Frameworks/Python.framework/ 开头的路径。"""
    return [p for p in load_paths(otool_l_output) if p.startswith(FRAMEWORK)]


def loader_ref(binary: Path, target: Path) -> str:
    """@loader_path/<从 binary 所在目录到 target 的相对路径>。"""
    return "@loader_path/" + os.path.relpath(target, binary.parent)


def install_names(f: Path) -> set[str]:
    """f 自己的 install name（只有 dylib 有）。otool -arch all -D 每种架构一段，段头是文件名那行。"""
    head = str(f)
    return {l for l in run("otool", "-arch", "all", "-D", f).splitlines()
            if l and l != head + ":" and not l.startswith(head + " (architecture ")}


def relocate(root: Path, framework_prefix: str) -> None:
    """root 下每个 Mach-O：写死 framework 的加载路径改成 loader_ref；dylib 自己的 id 改成 @loader_path/<文件名>
    （root/Python 就是 @loader_path/Python）。改完再查一遍，还有剩下的就报错退出。"""
    root, prefix = Path(root), framework_prefix.rstrip("/") + "/"
    for f in macho_files(root):
        refs = framework_refs(run("otool", "-arch", "all", "-L", f))
        if not refs:
            continue
        own, args = install_names(f), []
        for ref in refs:
            if ref in own:
                args += ["-id", "@loader_path/" + f.name]
                continue
            target = root / ref[len(prefix):] if ref.startswith(prefix) else None
            if target is None or not target.exists():
                raise SystemExit(f"{f} 加载的 {ref} 在 {root} 里找不到")
            args += ["-change", ref, loader_ref(f, target)]
        run("install_name_tool", *args, f)
    left = [f"  {f}: {r}" for f in macho_files(root) for r in framework_refs(run("otool", "-arch", "all", "-L", f))]
    if left:
        raise SystemExit("改完还有写死 Python.framework 的加载路径：\n" + "\n".join(left))


def archs(f: Path) -> list[str]:
    return run("lipo", "-archs", f).split()


def merge(arm_root: Path, x86_root: Path) -> None:
    """arm_root 里每个单架构 arm64 的 Mach-O，和 x86_root 同相对路径的单架构 x86_64 那份 lipo 合成一份，写回 arm_root。
    已是 universal 的跳过；只在一边有的、架构对不上的报错退出（先全查一遍，有错就一个都不合）。"""
    arm_root, x86_root = Path(arm_root), Path(x86_root)
    arm = {p.relative_to(arm_root) for p in macho_files(arm_root)}
    x86 = {p.relative_to(x86_root) for p in macho_files(x86_root)}
    lonely = [f"  {arm_root / r}" for r in sorted(arm - x86)] + [f"  {x86_root / r}" for r in sorted(x86 - arm)]
    if lonely:
        raise SystemExit("只在一边有的 Mach-O：\n" + "\n".join(lonely))
    todo, bad = [], []
    for rel in sorted(arm):
        a = archs(arm_root / rel)
        if len(a) > 1:
            continue  # 已是 universal（universal2 轮子两边是同一份）
        x = archs(x86_root / rel)
        if a == ["arm64"] and x == ["x86_64"]:
            todo.append(rel)
        else:
            bad.append(f"  {rel}: arm64 那边是 {' '.join(a)}，x86_64 那边是 {' '.join(x)}")
    if bad:
        raise SystemExit("架构对不上：\n" + "\n".join(bad))
    for rel in todo:
        out = arm_root / rel
        tmp = out.with_name(out.name + ".universal")
        run("lipo", "-create", out, x86_root / rel, "-output", tmp)
        shutil.copymode(out, tmp)
        os.replace(tmp, out)


def check(app: Path) -> None:
    """每个 Mach-O 都含 arm64 和 x86_64（文件名后缀就是它唯一架构的单架构程序除外，比如 find_all_keys_macos.arm64）；
    otool -L 里除了 /usr/lib/、/System/、@ 开头的，没有别的路径。有就全列出来、报错退出。"""
    bad = []
    for f in macho_files(Path(app)):
        a = archs(f)
        if not ARCHS <= set(a) and a != [f.suffix[1:]]:
            bad.append(f"  {f}: 只有 {' '.join(a)}")
        bad += [f"  {f}: 加载 {p}" for p in load_paths(run("otool", "-arch", "all", "-L", f)) if not p.startswith(ALLOWED)]
    if bad:
        raise SystemExit("包检查没过：\n" + "\n".join(bad))


def sign_order(root: Path) -> list[Path]:
    """要签的东西，由里到外：root 下的 Mach-O、.framework/Versions/<版本>/ 下直属的非 Mach-O 子件（如 tclConfig.sh、
    libtclstub.a：xattr 清掉扩展属性后必须先于同层 framework 主二进制重签）和嵌着的 .app（不含 root 自己），
    按路径深度从深到浅；同层的 framework 主二进制排在它的直属子件之后。"""
    root = Path(root)
    machos = set(macho_files(root))
    apps = {Path(d) for d, _, _ in os.walk(root) if d.endswith(".app") and Path(d) != root}
    fw_main, fw_subs = set(), set()
    for d, _, files in os.walk(root):
        dp = Path(d)
        if dp.parent.name == "Versions" and dp.parent.parent.suffix == ".framework" and not dp.is_symlink():
            main_name = dp.parent.parent.stem
            for name in files:
                p = dp / name
                if p.is_symlink() or name == "Info.plist":
                    continue
                if name == main_name:
                    fw_main.add(p)
                elif p not in machos:
                    fw_subs.add(p)
    return sorted(machos | apps | fw_subs, key=lambda p: (-len(p.parts), p in fw_main, str(p)))


def psf_team(pkgutil_output: str) -> str:
    """pkgutil --check-signature 的输出逐行核对，不在全文里找字串（证书名字里塞进这些字也过不了）：
    证书链之前的 Status 行一字不差是 PSF_STATUS，证书链第一项是
    「1. Developer ID Installer: Python Software Foundation (<10 位 Team ID>)」。返回 Team ID，不对就报错退出。"""
    status, first, in_chain = None, None, False
    for line in (l.strip() for l in pkgutil_output.splitlines()):
        if in_chain:
            if line:
                first = line
                break
        elif line == "Certificate Chain:":
            in_chain = True
        elif line.startswith("Status:") and status is None:
            status = line
    if status != PSF_STATUS:
        raise SystemExit(f"签名状态不对：{status or '没有 Status 行'}")
    m = PSF_SIGNER.fullmatch(first or "")
    if not m:
        raise SystemExit(f"证书链第一项不是 Python Software Foundation 的 Developer ID Installer：{first or '没有证书链'}")
    return m.group(1)


USAGE = "用法：" + __doc__.split("用法", 1)[1].split("\n", 1)[1].rstrip()


def main(argv: list[str]) -> None:
    cmd, args = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "relocate" and len(args) == 2:
        relocate(Path(args[0]), args[1])
    elif cmd == "merge" and len(args) == 2:
        merge(Path(args[0]), Path(args[1]))
    elif cmd == "check" and len(args) == 1:
        check(Path(args[0]))
        print(f"包检查通过：{args[0]}")
    elif cmd == "sign-order" and len(args) == 1:
        for p in sign_order(Path(args[0])):
            print(p)
    elif cmd == "psf-team" and not args:
        print(psf_team(sys.stdin.read()))
    else:
        raise SystemExit(USAGE)


if __name__ == "__main__":
    main(sys.argv[1:])
