"""测试脚本共用的小工具：check / raises / tmpdir / write_json / summary。

用法：from checks import check, raises, tmpdir, write_json, summary；脚本最后调 summary()，
最后一行 `FAILS: 0` 算过，有失败就按失败数退出。

导入本模块就建好这次运行的临时总目录 RUN，进程退出时整个删掉：tmpdir() 都建在它下面；
被测代码自己用 gettempdir()（回填 spool、fastdb 缓存）、子进程用 $TMPDIR，也都落在它下面，不在真的 $TMPDIR 留东西。
"""
import atexit, json, os, shutil, sys, tempfile
from pathlib import Path

RUN = Path(tempfile.mkdtemp(prefix="weexporter-test-"))
tempfile.tempdir = os.environ["TMPDIR"] = str(RUN)

@atexit.register
def _cleanup():
    for d, subs, _ in os.walk(RUN):  # 有的测试把目录改成只读，先放开才删得掉；符号链接不跟
        for s in subs:
            p = os.path.join(d, s)
            if not os.path.islink(p):
                try:
                    os.chmod(p, 0o700)
                except OSError:
                    pass
    shutil.rmtree(RUN, ignore_errors=True)

fails = 0

def check(label, ok, got=None):
    global fails
    print(("PASS " if ok else "FAIL ") + label + ("" if ok else "  got=" + repr(got)))
    if not ok:
        fails += 1

def raises(fn, exc, text=""):
    """fn() 抛出 exc、且提示里带 text 才算 True；不抛、抛别的、提示对不上都是 False。"""
    try:
        fn()
        return False
    except exc as e:
        return text in str(e)
    except Exception:
        return False

def tmpdir():
    return Path(tempfile.mkdtemp(dir=RUN))

def write_json(obj):
    """把 obj 写成临时目录里的 JSON 文件，返回路径。"""
    path = tmpdir() / "data.json"
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return path

def summary():
    print("FAILS:", fails)
    sys.exit(1 if fails else 0)
