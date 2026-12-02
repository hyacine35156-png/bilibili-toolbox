# -*- coding: utf-8 -*-
"""B站工具箱 · 一键验证脚本

用途：交付前跑一遍这个脚本，确认四层验证都通过
用法：python 一键验证.py
"""

import sys
import os
import json
import time
import pathlib
import subprocess
import traceback

PROJECT = r"C:\Users\15868\Doubao\chats\2026-08-29\new-chat\bilibili-danmaku-bot"
PY = r"C:\Users\15868\AppData\Local\Programs\Python\Python314\python.exe"

os.chdir(PROJECT)
sys.path.insert(0, PROJECT)

FAIL = []
PASS = []

def check(name, ok, detail=""):
    if ok:
        PASS.append(name)
        print(f"  PASS  {name}")
    else:
        FAIL.append((name, detail))
        print(f"  FAIL  {name}  {detail}")

print("=" * 78)
print("B站工具箱 · 一键验证")
print("=" * 78)
print()

# ============ 第0层：版本号 ============
print("[0] 版本号检查")
import config
print(f"  APP_VERSION = {config.APP_VERSION}")
check("版本号存在", bool(config.APP_VERSION))
print()

# ============ 第1层：语法 ============
print("[1] 语法检查（compileall）")
R = subprocess.run(
    [PY, "-W", "error::SyntaxWarning", "-m", "compileall", "-q",
     "main.py", "config.py", "bili_api.py", "app_settings.py",
     "tasks_config.py", "rush_stats.py", "watch_presets.py",
     "schedule_params.py", "http_client.py", "logging_util.py",
     "ui", "managers"],
    capture_output=True, text=True, encoding="utf-8", errors="replace")
check("compileall 通过", R.returncode == 0, R.stderr[:300])
print()

# ============ 第2层：单元测试 ============
print("[2] 单元测试")
R = subprocess.run(
    [PY, "-m", "unittest", "discover", "tests"],
    capture_output=True, text=True, encoding="utf-8", errors="replace")
last = (R.stderr or R.stdout).strip().split("\n")
for line in last[-3:]:
    print("  " + line)
check("单元测试通过", R.returncode == 0, (R.stderr or "")[-300:])
print()

# ============ 第3层：数据完整性 ============
print("[3] 数据完整性")
import tkinter as tk
from unittest.mock import patch

D = pathlib.Path("dist/data").resolve()
config.BASE_DIR = D
config.ACCOUNTS_FILE = D / "accounts.json"
config.CONFIG_FILE = D / "config.json"
config.DANMAKU_FILE = D / "danmaku.json"
config.ACT_ID_CACHE_FILE = D / "act_id_cache.json"
config.TASKS_FILE = D / "tasks_official.json"
config.WATCH_PRESETS_FILE = D / "watch_presets.json"

accs = json.loads((D / "accounts.json").read_text(encoding="utf-8"))
if isinstance(accs, dict):
    accs = accs.get("accounts", [])
print(f"  账号数: {len(accs)}")
check("账号数 = 7", len(accs) == 7, f"实际 {len(accs)}")

try:
    g = json.loads((D / "rush_groups.json").read_text(encoding="utf-8"))
    groups = g if isinstance(g, list) else g.get("groups", [])
    print(f"  任务组数: {len(groups)}")
    check("任务组数 = 8", len(groups) == 8, f"实际 {len(groups)}")
except Exception as e:
    check("任务组可读", False, str(e)[:100])

try:
    t = json.loads((D / "tasks_official.json").read_text(encoding="utf-8"))
    print(f"  任务总数: {len(t['tasks'])}")
    # v6.8.1: 绝区零3.3(27) -> 3.4(26)，总数 111 -> 110
    check("任务总数 = 110", len(t["tasks"]) == 110, f"实际 {len(t['tasks'])}")
except Exception as e:
    check("任务表可读", False, str(e)[:100])

try:
    wp = json.loads((D / "watch_presets.json").read_text(encoding="utf-8"))
    print(f"  看播方案: {len(wp.get('presets', []))}")
except Exception:
    pass
print()

# ============ 第4层：GUI ============
print("[4] GUI 启动 + 8页面切换")
ERRS = []
def cb(e, v, t):
    ERRS.append("".join(traceback.format_exception(e, v, t)))
tk.Tk.report_callback_exception = staticmethod(cb)

import tkinter.messagebox as mb
mb.showinfo = lambda *a, **k: None
mb.showwarning = lambda *a, **k: None
mb.showerror = lambda *a, **k: None

try:
    import main as M
    root = tk.Tk()
    root.geometry("1720x1080")
    app = M.DanmakuApp(root)
    for _ in range(20):
        root.update(); time.sleep(0.02)
    check("App 构建成功", True)

    TABS = ["danmaku", "shutdown", "watch", "code_export",
            "schedule", "account", "guide", "rush"]
    bad = 0
    for t2 in TABS:
        try:
            app.switch_tab(t2)
            for _ in range(6):
                root.update(); time.sleep(0.02)
        except Exception:
            bad += 1
    check("8页面切换正常", bad == 0, f"{bad} 个失败")
    check("无 Tk 异常", len(ERRS) == 0, f"{len(ERRS)} 个异常")
    if ERRS:
        print(ERRS[0][:500])
    root.destroy()
except Exception as e:
    check("GUI 启动", False, str(e)[:300])
    traceback.print_exc()
print()

# ============ exe 存在性 ============
print("[5] exe 产物")
ver = config.APP_VERSION.lstrip("v")
exe = pathlib.Path(f"dist/B站工具箱_{config.APP_VERSION}.exe")
if exe.exists():
    size = exe.stat().st_size / 1024 / 1024
    print(f"  找到: {exe.name}  ({size:.2f} MB)")
    check("exe 存在且大于 15MB", size > 15, f"{size:.2f} MB")
else:
    check("exe 存在", False, str(exe))
print()

# ============ 汇总 ============
print("=" * 78)
print(f"结果: {len(PASS)} PASS, {len(FAIL)} FAIL")
print("=" * 78)
if FAIL:
    print()
    print("失败项:")
    for name, detail in FAIL:
        print(f"  ✗ {name}")
        if detail:
            print(f"    {detail[:200]}")
    sys.exit(1)
else:
    print()
    print("  全部通过，可以交付")
    sys.exit(0)
