"""发版工具单测：按魔数认 Mach-O、挑出写死 Python.framework 的加载路径、改相对路径、两种架构合并、包检查、签名顺序。

用法：.venv/bin/python tests/test_release_tools.py
（用 clang 在临时目录里编小 dylib；不联网、不签名，只动临时目录）
"""
import glob, os, shutil, subprocess, sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "scripts"))
from checks import check, raises, tmpdir, summary

HOME = tmpdir()
os.environ.update({"HOME": str(HOME), "XDG_CONFIG_HOME": str(HOME / ".config")})

import release_tools as rt

TOOL = str(HERE.parent / "scripts" / "release_tools.py")
HOSTPY = "/usr/bin/python3"  # build_release.sh 用它跑 release_tools.py；命令行那几条也拿它跑，顺带守住老版本 Python 能用
FW = "/Library/Frameworks/Python.framework/Versions/3.15/"
LIB = "int f(void) { return 1; }\n"
MAIN = "int main(void) { return 0; }\n"


def csrc(text):
    """C 源码写进临时目录（多架构编译时 clang 每种架构各读一遍源码，不能从 stdin 喂）。"""
    path = tmpdir() / "src.c"
    path.write_text(text)
    return path


def pick_sdk():
    """命令行工具常带一个比链接器新的 SDK，链不了；挑第一个能链出 arm64 + x86_64 的。"""
    dev = subprocess.run(["xcode-select", "-p"], capture_output=True, text=True).stdout.strip()
    src = csrc(LIB)
    for sdk in [os.environ.get("SDKROOT", "")] + sorted(glob.glob(dev + "/SDKs/MacOSX*.*.sdk"), reverse=True):
        if sdk and subprocess.run(["clang", "-isysroot", sdk, "-arch", "arm64", "-arch", "x86_64", "-dynamiclib",
                                   str(src), "-o", str(src.with_suffix(".dylib"))], capture_output=True).returncode == 0:
            return sdk
    raise SystemExit("没有能链出 arm64 + x86_64 的 SDK")

os.environ["SDKROOT"] = pick_sdk()


def cc(out, *flags, src=LIB, libs=()):
    """把一小段 C 编成 out；flags 给 -dynamiclib / -bundle、-arch、-install_name，libs 是要链接的 dylib。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["clang", str(csrc(src)), *map(str, libs), *flags, "-o", str(out)], capture_output=True, check=True)
    return out

def archs(p):
    return sorted(subprocess.run(["lipo", "-archs", str(p)], capture_output=True, text=True, check=True).stdout.split())

def otool(p, flag="-L"):
    return subprocess.run(["otool", flag, str(p)], capture_output=True, text=True, check=True).stdout

def tool(*args):
    return subprocess.run([HOSTPY, TOOL, *map(str, args)], capture_output=True, text=True)


# ---------- framework_refs ----------
THIN = f"""{FW}lib/python3.15/lib-dynload/_ssl.cpython-315-darwin.so:
\t{FW}Python (compatibility version 3.15.0, current version 3.15.0)
\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1351.0.0)
\t@rpath/x.dylib (compatibility version 0.0.0, current version 0.0.0)
"""
check("framework_refs 只挑 Python.framework 下的那条", rt.framework_refs(THIN) == [FW + "Python"], rt.framework_refs(THIN))
FAT = "".join(f"""{FW}Python (architecture {a}):
\t{FW}Python (compatibility version 3.15.0, current version 3.15.0)
\t{FW}lib/libssl.3.dylib (compatibility version 3.0.0, current version 3.0.0)
\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0, current version 1351.0.0)
""" for a in ("x86_64", "arm64"))
check("framework_refs 多架构各列一遍只算一次；文件名那行不算", rt.framework_refs(FAT) == [FW + "Python", FW + "lib/libssl.3.dylib"],
      rt.framework_refs(FAT))
check("framework_refs 没有就是空", rt.framework_refs("/x.so:\n\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0)\n") == [])

# ---------- loader_ref ----------
got = rt.loader_ref(Path("/a/python/lib/python3.15/lib-dynload/_ssl.so"), Path("/a/python/lib/libssl.3.dylib"))
check("loader_ref 扩展模块 → 上两级的 lib", got == "@loader_path/../../libssl.3.dylib", got)
got = rt.loader_ref(Path("/a/python/bin/python3.15"), Path("/a/python/Python"))
check("loader_ref bin 里的程序 → 上一级的 Python", got == "@loader_path/../Python", got)
got = rt.loader_ref(Path("/a/python/Python"), Path("/a/python/Python"))
check("loader_ref 同一目录", got == "@loader_path/Python", got)

# ---------- macho_files ----------
d = tmpdir()
lib = cc(d / "libx.dylib", "-dynamiclib", "-arch", "arm64")
(d / "notes.txt").write_text("不是 Mach-O\n")
(d / "tiny").write_bytes(b"\xfe")
(d / "sub").mkdir()
shutil.copy(lib, d / "sub" / "renamed.txt")
os.symlink("libx.dylib", d / "link.dylib")
got = sorted(rt.macho_files(d))
check("macho_files 按魔数认：编出来的 dylib、改名成 .txt 的都算；文本、短文件、符号链接不算",
      got == sorted([lib, d / "sub" / "renamed.txt"]), got)
check("macho_files 多架构（cafebabe）也认", rt.macho_files(cc(tmpdir() / "u" / "u.so", "-bundle", "-arch", "arm64", "-arch", "x86_64").parent) != [])

# ---------- relocate ----------
root = tmpdir() / "python"
py = cc(root / "Python", "-dynamiclib", "-arch", "arm64", "-install_name", FW + "Python")
ssl = cc(root / "lib" / "libssl.3.dylib", "-dynamiclib", "-arch", "arm64", "-install_name", FW + "lib/libssl.3.dylib")
mod = cc(root / "lib/python3.15/lib-dynload/_ssl.so", "-bundle", "-arch", "arm64", libs=[py, ssl])
exe = cc(root / "bin/python3.15", "-arch", "arm64", src=MAIN, libs=[py])
os.symlink("python3.15", root / "bin/python3")
rt.relocate(root, FW)
check("relocate 扩展模块改成 @loader_path 相对路径", "\t@loader_path/../../../Python " in otool(mod)
      and "\t@loader_path/../../libssl.3.dylib " in otool(mod), otool(mod))
check("relocate 可执行文件改成 @loader_path/../Python", "\t@loader_path/../Python " in otool(exe), otool(exe))
check("relocate Python 的 id 改成 @loader_path/Python", otool(py, "-D").splitlines()[1:] == ["@loader_path/Python"], otool(py, "-D"))
check("relocate 别的 dylib 的 id 也改成 @loader_path/<文件名>", otool(ssl, "-D").splitlines()[1:] == ["@loader_path/libssl.3.dylib"],
      otool(ssl, "-D"))
check("relocate 之后一条 framework 路径都不剩", all(not rt.framework_refs(otool(f)) for f in rt.macho_files(root)))

gone = cc(tmpdir() / "libgone.dylib", "-dynamiclib", "-arch", "arm64", "-install_name", FW + "lib/libgone.dylib")
root2 = tmpdir() / "python"
cc(root2 / "lib/_x.so", "-bundle", "-arch", "arm64", libs=[gone])
check("relocate 被引用的文件包里没有：报错退出、点名", raises(lambda: rt.relocate(root2, FW), SystemExit, "libgone.dylib"))
other = cc(tmpdir() / "libold.dylib", "-dynamiclib", "-arch", "arm64",
           "-install_name", "/Library/Frameworks/Python.framework/Versions/3.14/Python")
root3 = tmpdir() / "python"
cc(root3 / "Python", "-dynamiclib", "-arch", "arm64", "-install_name", FW + "Python")
cc(root3 / "lib/_y.so", "-bundle", "-arch", "arm64", libs=[other])
check("relocate 别的 Python 版本的 framework 路径：报错退出", raises(lambda: rt.relocate(root3, FW), SystemExit, "3.14/Python"))

# universal 多架构下只有非宿主架构（x86_64）切片带 Python.framework 路径时，relocate -arch all 也能扫出并改掉
root_u = tmpdir() / "python_uni"
py_u = cc(root_u / "Python", "-dynamiclib", "-arch", "arm64", "-arch", "x86_64", "-install_name", FW + "Python")
mod_arm = cc(tmpdir() / "u_arm.so", "-bundle", "-arch", "arm64")
mod_x86 = cc(tmpdir() / "u_x86.so", "-bundle", "-arch", "x86_64", libs=[py_u])
mod_u = root_u / "lib/python3.15/lib-dynload/_only_x86_ref.so"
mod_u.parent.mkdir(parents=True, exist_ok=True)
subprocess.run(["lipo", "-create", str(mod_arm), str(mod_x86), "-output", str(mod_u)], check=True)
rt.relocate(root_u, FW)
otool_all_mod = subprocess.run(["otool", "-arch", "all", "-L", str(mod_u)], capture_output=True, text=True, check=True).stdout
otool_all_py = subprocess.run(["otool", "-arch", "all", "-D", str(py_u)], capture_output=True, text=True, check=True).stdout
check("relocate -arch all：仅 x86_64 切片引用 Python.framework 时也完整改成 @loader_path",
      not rt.framework_refs(otool_all_mod) and "@loader_path/../../../Python" in otool_all_mod
      and FW not in otool_all_py and "@loader_path/Python" in otool_all_py,
      (otool_all_mod, otool_all_py))

# ---------- merge ----------
arm, x86 = tmpdir() / "site-arm64", tmpdir() / "site-x86_64"
for a, side in (("arm64", arm), ("x86_64", x86)):
    cc(side / "zstandard/backend_c.so", "-bundle", "-arch", a)
    (side / "zstandard/__init__.py").write_text("")
    shutil.copytree(Path(cc(tmpdir() / "Crypto" / "_raw.abi3.so", "-bundle", "-arch", "arm64", "-arch", "x86_64")).parent,
                    side / "Crypto")  # universal2 轮子：两边各一份
uni_before = (arm / "Crypto/_raw.abi3.so").read_bytes()
rt.merge(arm, x86)
check("merge 两份单架构合成 universal，写回 arm64 那边", archs(arm / "zstandard/backend_c.so") == ["arm64", "x86_64"],
      archs(arm / "zstandard/backend_c.so"))
check("merge x86_64 那边不动", archs(x86 / "zstandard/backend_c.so") == ["x86_64"])
check("merge 已是 universal 的跳过", (arm / "Crypto/_raw.abi3.so").read_bytes() == uni_before)
check("merge 后权限照旧（可执行位还在）", os.access(arm / "zstandard/backend_c.so", os.X_OK))

arm2, x862 = tmpdir(), tmpdir()
cc(arm2 / "a.so", "-bundle", "-arch", "arm64")
cc(x862 / "a.so", "-bundle", "-arch", "x86_64")
cc(arm2 / "pkg/b.so", "-bundle", "-arch", "arm64")
r = tool("merge", arm2, x862)
check("merge x86_64 那边少一个文件：退出非 0、点名", r.returncode != 0 and "b.so" in r.stderr, r)
check("merge 出错时什么都没合", archs(arm2 / "a.so") == ["arm64"])
cc(x862 / "pkg/b.so", "-bundle", "-arch", "x86_64")
cc(x862 / "c.so", "-bundle", "-arch", "x86_64")
check("merge 只在 x86_64 那边有的也报错", raises(lambda: rt.merge(arm2, x862), SystemExit, "c.so"))
arm3, x863 = tmpdir(), tmpdir()
cc(arm3 / "a.so", "-bundle", "-arch", "arm64")
cc(x863 / "a.so", "-bundle", "-arch", "arm64")
check("merge x86_64 那边不是 x86_64：报错退出", raises(lambda: rt.merge(arm3, x863), SystemExit, "a.so"))

# ---------- check ----------
app = tmpdir() / "X.app"
cc(app / "Contents/MacOS/X", "-arch", "arm64", "-arch", "x86_64", src=MAIN)
cc(app / "Contents/Resources/lib/libok.dylib", "-dynamiclib", "-arch", "arm64", "-arch", "x86_64",
   "-install_name", "@loader_path/libok.dylib")
r = tool("check", app)
check("check 两种架构齐、只链系统库和 @ 路径：通过", r.returncode == 0, r)
thin = cc(app / "Contents/Resources/only_arm.so", "-bundle", "-arch", "arm64")
r = tool("check", app)
check("check 只有 arm64 的 Mach-O：退出非 0、点名", r.returncode != 0 and "only_arm.so" in r.stderr, r)
thin.unlink()
for a in ("arm64", "x86_64"):  # 密钥扫描器按架构各一份，文件名后缀就是它的架构
    cc(app / f"Contents/Resources/bin/find_all_keys_macos.{a}", "-arch", a, src=MAIN)
r = tool("check", app)
check("check 文件名后缀和架构对得上的单架构程序放行", r.returncode == 0, r)
cc(app / "Contents/Resources/bin/find_all_keys_macos.x86_64", "-arch", "arm64", src=MAIN)
r = tool("check", app)
check("check 后缀写 x86_64、实际是 arm64：退出非 0", r.returncode != 0 and "find_all_keys_macos.x86_64" in r.stderr, r)
cc(app / "Contents/Resources/bin/find_all_keys_macos.x86_64", "-arch", "x86_64", src=MAIN)
dep = cc(tmpdir() / "libdep.dylib", "-dynamiclib", "-arch", "arm64", "-arch", "x86_64",
         "-install_name", "/opt/weexporter-test/libdep.dylib")
cc(app / "Contents/Resources/uses_dep.so", "-bundle", "-arch", "arm64", "-arch", "x86_64", libs=[dep])
r = tool("check", app)
check("check 链到包外的绝对路径：退出非 0、列出那条路径", r.returncode != 0 and "/opt/weexporter-test/libdep.dylib" in r.stderr, r)
check("check 进程内调用同样报错退出", raises(lambda: rt.check(app), SystemExit, "/opt/weexporter-test/libdep.dylib"))
(app / "Contents/Resources/uses_dep.so").unlink()

# universal Mach-O 中 arm64 切片干净、仅 x86_64 切片链了外部绝对路径：otool -arch all -L 必须检出（防 Apple 芯片构建机漏检 x86_64 切片）
dep_x86 = cc(tmpdir() / "libx86only.dylib", "-dynamiclib", "-arch", "x86_64",
             "-install_name", "/opt/weexporter-test/libx86only.dylib")
clean_arm = cc(tmpdir() / "slice_arm.so", "-bundle", "-arch", "arm64")
dirty_x86 = cc(tmpdir() / "slice_x86.so", "-bundle", "-arch", "x86_64", libs=[dep_x86])
sneaky = app / "Contents/Resources/sneaky_universal.so"
subprocess.run(["lipo", "-create", str(clean_arm), str(dirty_x86), "-output", str(sneaky)], check=True)
check("check -arch all：arm64 切片干净但 x86_64 切片链包外绝对路径 → 检出并报错退出",
      raises(lambda: rt.check(app), SystemExit, "/opt/weexporter-test/libx86only.dylib"))

# ---------- sign_order ----------
app = tmpdir() / "Y.app"
main_exe = cc(app / "Contents/MacOS/Y", "-arch", "arm64", src=MAIN)
inner = cc(app / "Contents/Resources/python/Resources/Python.app/Contents/MacOS/Python", "-arch", "arm64", src=MAIN)
pylib = cc(app / "Contents/Resources/python/Python", "-dynamiclib", "-arch", "arm64")
(app / "Contents/Resources/python/README.txt").write_text("不签\n")
order = rt.sign_order(app)
inner_app = app / "Contents/Resources/python/Resources/Python.app"
check("sign_order 列出全部 Mach-O 和嵌着的 .app，不含 app 自己", sorted(order) == sorted([main_exe, inner, pylib, inner_app]), order)
check("sign_order 由里到外：Python.app 在它里面的程序之后、在更浅的文件之前",
      order.index(inner) < order.index(inner_app) < order.index(pylib) < order.index(main_exe), order)
r = tool("sign-order", app)
check("sign-order 命令行每行一个路径", r.returncode == 0 and r.stdout.splitlines() == [str(p) for p in order], r)

fw_ver = app / "Contents/Resources/python/Frameworks/Tcl.framework/Versions/9.0"
tcl_bin = cc(fw_ver / "Tcl", "-dynamiclib", "-arch", "arm64")
tcl_cfg = fw_ver / "tclConfig.sh"
tcl_stub = fw_ver / "libtclstub.a"
tcl_cfg.write_text("# cfg\n")
tcl_stub.write_bytes(b"!<arch>\n")
(fw_ver / "Info.plist").write_text("<plist/>")
os.symlink("9.0", fw_ver.parent / "Current")
fw_order = rt.sign_order(app)
check("sign_order 包含 framework 版本目录直属子件，且排在同层 framework 主二进制之前（跳过 Info.plist 和 Current 软链）",
      tcl_cfg in fw_order and tcl_stub in fw_order and (fw_ver / "Info.plist") not in fw_order
      and fw_order.index(tcl_cfg) < fw_order.index(tcl_bin) and fw_order.index(tcl_stub) < fw_order.index(tcl_bin), fw_order)

# ---------- psf_team（pkgutil --check-signature 的输出逐行核对） ----------
def sig(status, first, rest="    2. Developer ID Certification Authority\n    3. Apple Root CA\n"):
    return (f'Package "python-3.15.3-macos11.pkg":\n   {status}\n   Notarization: trusted by the Apple notary service\n'
            f"   Signed with a trusted timestamp on: 2026-10-07 12:00:00 +0000\n   Certificate Chain:\n    {first}\n"
            "       Expires: 2027-02-01 22:12:15 +0000\n       SHA256 Fingerprint:\n           AB CD EF\n"
            f"       {'-' * 72}\n{rest}")
OK_STATUS = "Status: signed by a developer certificate issued by Apple for distribution"
PSF = "1. Developer ID Installer: Python Software Foundation (ABCDE12345)"
check("psf_team 真实格式：返回 Team ID", rt.psf_team(sig(OK_STATUS, PSF)) == "ABCDE12345", rt.psf_team(sig(OK_STATUS, PSF)))
evil = "1. Developer ID Installer: Python Software Foundation (ABCDE12345) " + OK_STATUS
check("psf_team 不可信证书、名字里塞了那两句话：报错退出",
      raises(lambda: rt.psf_team(sig("Status: signed by untrusted certificate", evil)), SystemExit, "untrusted"))
check("psf_team 那两句话只出现在证书链里、Status 行是别的：报错退出",
      raises(lambda: rt.psf_team(sig("Status: no signature", PSF, rest=f"    2. {OK_STATUS}\n")), SystemExit, "no signature"))
check("psf_team Status 行多了字：报错退出",
      raises(lambda: rt.psf_team(sig(OK_STATUS + " (revoked)", PSF)), SystemExit, "revoked"))
check("psf_team 证书链第一项是别人、PSF 排第二：报错退出",
      raises(lambda: rt.psf_team(sig(OK_STATUS, "1. Developer ID Installer: Someone Else (ZZZZZ99999)",
                                      rest="    " + PSF.replace("1.", "2.") + "\n")), SystemExit, "Someone Else"))
check("psf_team 第一项是别人、名字里夹着 PSF 那一整句：报错退出",
      raises(lambda: rt.psf_team(sig(OK_STATUS, "1. Developer ID Installer: Mallory (ZZZZZ99999) " + PSF)), SystemExit, "Mallory"))
check("psf_team 名字只是以 PSF 开头：报错退出",
      raises(lambda: rt.psf_team(sig(OK_STATUS, "1. Developer ID Installer: Python Software Foundation Evil (ABCDE12345)")),
             SystemExit, "Evil"))
check("psf_team Team ID 不是 10 位大写字母数字：报错退出",
      raises(lambda: rt.psf_team(sig(OK_STATUS, "1. Developer ID Installer: Python Software Foundation (abc)")), SystemExit, "(abc)"))
check("psf_team 没有证书链：报错退出", raises(lambda: rt.psf_team(f"   {OK_STATUS}\n"), SystemExit, "证书链"))
r = subprocess.run([HOSTPY, TOOL, "psf-team"], input=sig(OK_STATUS, PSF), capture_output=True, text=True)
check("psf-team 命令行从标准输入读、打印 Team ID", r.returncode == 0 and r.stdout == "ABCDE12345\n", r)
r = subprocess.run([HOSTPY, TOOL, "psf-team"], input=sig("Status: signed by untrusted certificate", evil), capture_output=True, text=True)
check("psf-team 不对：退出非 0、什么都不打印到标准输出", r.returncode != 0 and r.stdout == "", r)

# ---------- 命令行 ----------
r = tool()
check("不带子命令：退出非 0、给用法", r.returncode != 0 and "用法" in r.stderr, r)
r = tool("merge", arm)
check("参数个数不对：退出非 0、给用法", r.returncode != 0 and "用法" in r.stderr, r)

summary()
