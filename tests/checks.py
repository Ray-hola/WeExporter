"""测试脚本共用的小工具：check / raises / tmpdir / write_json / summary。

用法：from checks import check, raises, tmpdir, write_json, summary；脚本最后调 summary()，
最后一行 `FAILS: 0` 算过，有失败就按失败数退出。
"""
import json, sys, tempfile
from pathlib import Path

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
    return Path(tempfile.mkdtemp())

def write_json(obj):
    """把 obj 写成临时目录里的 JSON 文件，返回路径。"""
    path = tmpdir() / "data.json"
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return path

def summary():
    print("FAILS:", fails)
    sys.exit(1 if fails else 0)
