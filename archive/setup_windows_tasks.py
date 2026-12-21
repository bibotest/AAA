#!/usr/bin/env python3
"""
一键注册 / 移除 Windows 计划任务（解决无常驻监控进程、每天不自动启动的问题）

默认注册两个工作日自动任务（仅当前用户生效，无需管理员权限）：
  1) AAA_Intraday_Monitor : 每周一至周五 09:10 自动启动盘中监控 intraday_minute_monitor.py
  2) AAA_Daily_Scanner    : 每周一至周五 15:15 自动执行盘后选股 daily_scanner.py + A/B 对比

用法：
  python setup_windows_tasks.py          # 注册并验证两个定时任务
  python setup_windows_tasks.py --remove # 移除两个定时任务
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TASK_INTRADAY = "AAA_Intraday_Monitor"
TASK_DAILY = "AAA_Daily_Scanner"


def _write_runners() -> tuple[Path, Path]:
    py_exe = sys.executable
    bat_intraday = BASE_DIR / "_run_intraday.bat"
    bat_daily = BASE_DIR / "_run_daily_close.bat"

    bat_intraday.write_text(
        f'@echo off\r\ncd /d "{BASE_DIR}"\r\n"{py_exe}" intraday_minute_monitor.py >> intraday_monitor.log 2>&1\r\n',
        encoding="utf-8",
    )
    bat_daily.write_text(
        f'@echo off\r\ncd /d "{BASE_DIR}"\r\n'
        f'"{py_exe}" daily_scanner.py >> daily_scanner.log 2>&1\r\n'
        f'if exist branch_ab_compare.py "{py_exe}" branch_ab_compare.py >> daily_scanner.log 2>&1\r\n',
        encoding="utf-8",
    )
    return bat_intraday, bat_daily


def _run_schtasks(args: list[str]) -> bool:
    res = subprocess.run(["schtasks"] + args, text=True, capture_output=True)
    if res.stdout.strip():
        print(res.stdout.strip())
    if res.stderr.strip():
        print(res.stderr.strip())
    return res.returncode == 0


def main() -> None:
    if os.name != "nt":
        print("当前非 Windows 系统，跳过 schtasks 注册。")
        return

    if "--remove" in sys.argv:
        for name in (TASK_INTRADAY, TASK_DAILY):
            print(f"移除计划任务: {name}")
            _run_schtasks(["/Delete", "/TN", name, "/F"])
        return

    bat_intraday, bat_daily = _write_runners()
    print(f"已生成启动脚本: {bat_intraday.name}, {bat_daily.name}")

    ok1 = _run_schtasks([
        "/Create", "/F",
        "/TN", TASK_INTRADAY,
        "/TR", f'"{bat_intraday}"',
        "/SC", "WEEKLY", "/D", "MON,TUE,WED,THU,FRI",
        "/ST", "09:10",
    ])
    ok2 = _run_schtasks([
        "/Create", "/F",
        "/TN", TASK_DAILY,
        "/TR", f'"{bat_daily}"',
        "/SC", "WEEKLY", "/D", "MON,TUE,WED,THU,FRI",
        "/ST", "15:15",
    ])
    if ok1 and ok2:
        print("\n[OK] 两个 Windows 自动计划任务注册成功（周一至周五 09:10 盘中盯盘 / 15:15 盘后选股）。")
    else:
        print("\n[提示] 若权限受限，请用管理员 PowerShell 运行 `python setup_windows_tasks.py`。")


if __name__ == "__main__":
    main()
