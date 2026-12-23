# AAA 个人 A 股监控与复盘系统

## 日常运行

在项目根目录打开 PowerShell。首次配置时，若本机还没有 `config.py`，复制 `config.example.py` 为 `config.py`，填入本机密钥、持仓及数据路径。保留已有私人配置。

| 时段 | 命令 | 用途 |
| --- | --- | --- |
| 09:00 前后 | `./.venv/Scripts/python.exe intraday_minute_monitor.py` | 常驻监控持仓、观察池和雷达。工作日 17:00 至 17:15 期间尝试启动分钟复盘，需保持进程运行至结束 |
| 15:30 后 | `./.venv/Scripts/python.exe daily_scanner.py` | 更新日线、检查分钟行情、生成次日观察池 |
| 手动复盘 | `./.venv/Scripts/python.exe sync_daily_minutes.py` | 优先复用当日分钟缓存。加 `--refresh` 强制重新拉取，加 `--cleanup` 在分析后清理当次缓存 |
| 网页看板 | `./.venv/Scripts/python.exe tools/sync_radar_and_web.py --serve --port 8765 --open` | 启动本地看板。系统 Python 已配好依赖时也可双击 `启动复盘看板.bat` |

## 文件在哪里

| 位置 | 内容 |
| --- | --- |
| 项目根目录 | 日常入口、私人配置、主库 `ashare_20y.db`、持仓 `position_history.json`、观察池 `watchlist.json`、雷达配置、前瞻状态与网页看板 |
| [reports/](reports/) | 每日分钟复盘 `daily_minute_review_日期.md` |
| [runtime/state/](runtime/state/) | 每日盘中状态、NGA 去重进度 |
| [runtime/logs/](runtime/logs/) | 信号流水 `signal_journal.csv`、模型记录 `model_forward_log.csv`、狼楼日志和历史启动日志 |
| [minute_cache/](minute_cache/) | 分钟行情、交易日历、每日观察池快照和微信推送归档 `wechat_push_log_日期.jsonl` |
| [aaa_core/](aaa_core/) | 持仓、手数、交易日历、行情接口、结构分析、各类雷达和网页组件 |
| [tools/](tools/) 和 [docs/research/](docs/research/) | 数据同步、维护工具、回测脚本和研究记录 |
| [tests/](tests/) | 离线测试 |
| [archive/](archive/) | 旧安装器、旧版升级脚本和 A/B 历史资料。旧安装器可能覆盖代码，请勿用于当前版本 |
| `backups/` | 本机备份及临时交接笔记，包含私人文件，不参与同步 |

## 换电脑与维护

- 同步目录时一并带上 `aaa_core/`。项目外脚本如有旧导入，改用 `from aaa_core import position_history` 等新路径。
- 运行状态和默认日志优先使用 `runtime/`。仅有根目录旧文件时继续读写旧文件。两处都有时优先使用新文件，不会自动合并。自定义信号流水路径保持不变。
- 迁移或批量改写数据库前，运行 `./.venv/Scripts/python.exe backup_db.py`。脚本用 SQLite 备份接口生成快照，检查 `PRAGMA quick_check` 和日线表，成功后打印备份路径。
- 离线测试命令为 `./.venv/Scripts/python.exe -m unittest discover -s tests -v`。推荐在只含模板配置的临时副本中运行，避免接触实盘文件。
