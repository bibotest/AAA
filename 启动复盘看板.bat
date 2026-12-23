@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动 AAA V4.0 实时复盘看板（自动补全 20 日板块 + 多源快讯 + 持仓量价）...
python tools/sync_radar_and_web.py --serve --port 8765 --open
pause
