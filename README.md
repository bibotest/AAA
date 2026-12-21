# AAA 个人 A 股量化监控与复盘系统（V3.6）

## 每日运行速查（只记这 2 条）

| 时段 | 执行命令 | 作用 |
| :--- | :--- | :--- |
| **09:00 盘前启动（全天常驻）** | `python intraday_minute_monitor.py` | 盘中持仓/观察池/大盘/主线板块监控 + NGA 狼楼轮询 + 17:00 自动盘后分钟复盘 |
| **15:30 盘后 / 晚间执行一次** | `python daily_scanner.py` | 更新本地日线 SQLite 数据库并生成次日 `watchlist.json` 观察池 |
| **随时手动复盘（可选）** | `python sync_daily_minutes.py` | 命中本地 `minute_cache/*.csv.gz` 零网络复跑；加 `--refresh` 强制重拉、`--cleanup` 删缓存 |

## 目录结构

- **核心启动入口**：`intraday_minute_monitor.py`、`daily_scanner.py`、`sync_daily_minutes.py`
- **核心策略模块**：`lot_sizing.py`（实盘手数与轻仓全 T）、`rebound.py`（B 反结构）、`trend_model_lab.py`（MA55 趋势基线）、`sentiment_pool.py`（连板情绪池）、`market_radars.py`（大盘/外盘雷达）、`sector_radar.py`（主线板块雷达）、`nga_wolf_monitor.py`（狼楼监控）
- **本地建库与备份**：`build_local_db.py`、`backup_db.py`
- **低频运维工具 (`tools/`)**：`sync_etf_and_minutes.py`、`fetch_hist_5m_baostock.py`、`dev.sh`
- **历史归档 (`archive/`)**：`upgrade_v34.py`、`setup_windows_tasks.py`、`branch_ab_compare.py`、`research_rebound.py`
- **单元测试 (`tests/`)**：运行 `python -m unittest discover -s tests -v`

## 本地配置说明

复制 `config.example.py` 为 `config.py`（已被 `.gitignore` 忽略，永不上传）并填写 `SERVERCHAN_KEY`、`HOLDINGS`、`POSITION_WEIGHTS`、`POSITION_SHARES`。
