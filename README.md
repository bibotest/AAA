# AAA · A 股行情与交易信号研究

`main` 保留已确认的运行版本，`dev` 用于日常开发。`v3.0.0` 标记原始 V3 代码，不代表已验证策略收益。参见 [开发约定](CLAUDE.md)、[单日基准记录](docs/research/v3.0.0.md)、[V3.1 离线验证](docs/research/v3.1-offline.md)、[策略研究模板](docs/research/TEMPLATE.md)。

## 新环境（Windows Git Bash）

在项目根目录执行，以下命令以 Python 3.14 为例。已有环境可跳过创建步骤。

```bash
git switch dev
python -m venv .venv
source .venv/Scripts/activate
python -m pip install -r requirements.txt
cp -n config.example.py config.py
python -m unittest discover -s tests -v
```

模板默认无持仓、无板块，未设置 `SERVERCHAN_KEY` 环境变量时不推送。只在本机的 `config.py` 填写持仓和板块。离线测试使用模板和临时数据，不需要真实配置或行情库。

- `python build_local_db.py`：联网建库；`--update` 只补最近 10 根日线，不保证补全更早缺口。
- `python daily_scanner.py`：盘后扫描，可能联网并写入次日观察清单及推送记录。
- `python intraday_minute_monitor.py`：持续盯盘，启动时可能发通知。不用于离线测试。

## 日常开发

```bash
bash tools/dev.sh sync
# 修改后先运行专项验证，逐个暂存本次文件，例如 git add -- tests/test_offline.py
git diff --cached
bash tools/dev.sh finish 'test: 增加盘后选股回归用例'
```

`sync` 只快进更新干净的 `dev`。`finish` 检查暂存区和远程起点，运行离线测试，成功后提交并仅推送到 `origin/dev`，最后核对提交号。脚本按 `bibotest/AAA` 的标准 GitHub HTTPS 或 SSH 地址校验远端。助手按任务调用流程，不会在编辑器每次保存时上传文件；手动开发需自己执行。忽略规则不能识别源代码里写死的密钥，提交前仍须审查差异。

若推送失败，保留本地提交。先 `git fetch origin`，检查 `git log --oneline --left-right origin/dev...dev`，核实待发布内容并重新测试，确认仅含预期提交后再用 `git push origin dev:dev`。出现分叉先协调，禁止强推。

发布时核对 `git diff main...dev`、测试和策略档案，经确认再合入 `main` 并标记重要版本。需要并行运行稳定版时，可在开发目录执行 `git worktree add ../AAA-stable main`，单独准备环境与配置；不要让两个版本共用可写的数据库、观察清单或推送状态。旧标签可在新目录用 `git worktree add --detach ../AAA-baseline v3.0.0` 查看。

## 数据库备份与恢复

迁移或批量改写前，预留至少一份完整数据库的空间，运行：

```bash
python backup_db.py
# 指定独立备份位置或其他源库（示例）
python backup_db.py --source ashare_20y.db --output E:/AAA-backups
```

默认从 `config.DB_PATH` 只读打开，使用 SQLite 在线备份 API 包含已提交的 WAL 数据。备份经 `quick_check` 和日线表非空校验后才在 `backups/` 下生成时间戳文件；目标文件系统须支持硬链接（如 NTFS）。备份失败时停止迁移。定期将校验过的快照另存到独立磁盘，本地同盘副本不能防止磁盘损坏。

恢复时先停止相关写入，保留原库及其 WAL/SHM 文件。将快照复制到**全新文件名**，通过本地 `config.py` 的 `DB_PATH` 指向副本，检查 `PRAGMA integrity_check`、日线行数、最新交易日和程序兼容性，通过后再恢复使用。不要覆盖正在打开的数据库；Git 回退不会还原本地数据。
