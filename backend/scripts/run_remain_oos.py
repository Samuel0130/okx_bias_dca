from __future__ import annotations

import os
import subprocess
import sys

os.environ["BACKTEST_OFFLINE"] = ""
os.environ["PYTHONIOENCODING"] = "utf-8"

script = "backend/scripts/sweep_week.py"
windows = ["2026-07-31 18:15", "2026-08-07 18:15"]
for end in windows:
    print(f"===== 窗口结束 {end} (7天) =====", flush=True)
    rc = subprocess.call(
        [sys.executable, "-u", script, "--end", end, "--days", "7", "--stage", "oos"]
    )
    if rc != 0:
        print(f"窗口 {end} 退出码 {rc}", flush=True)
print("===== 全部完成 =====", flush=True)
