"""复制为 config.py 后再配置。不要在模板中填写真实密钥或持仓。"""
import os

SERVERCHAN_KEY = os.getenv("SERVERCHAN_KEY", "")  # 留空时仅打印，不发送微信
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "ashare_20y.db")
WATCHLIST_PATH = os.path.join(BASE_DIR, "watchlist.json")
LAST_DATE_PATH = os.path.join(BASE_DIR, "last_pushed_date.txt")
JOURNAL_PATH = os.path.join(BASE_DIR, "runtime", "logs", "signal_journal.csv")

# 取消示例注释后替换为自己的参数；涨跌幅、偏离度单位为百分数。
HOLDINGS = [
    # {"tx_code": "shXXXXXX", "name": "示例", "us_pair": (),
    #  "rev_t_gap": 3.0, "rev_t_vwap": 2.0, "pos_t_vwap": -2.0, "stop_pct": -5.0},
]
SECTORS = [
    # ("szXXXXXX", "板块名称"),
]

# 实盘持股股数/ETF份数（用于盘中推送和盘后回测按科创板200股/主板100股手数校验）
POSITION_SHARES = {
    # "sz300502": 600,
    # "sh688521": 233,
}

# 可选：大盘与自选股盘中实时量能/缩转放脉冲参数（默认与 ashare-volpulse 完全一致）
VOL_PULSE_CONFIG = {
    # "enabled": True,
    # "slope_window": 5,               # 滚动斜率窗口（分钟，可选 3/5/10）
    # "surge_slope_threshold": 3.0,    # 急放量斜率阈值（%/分）
    # "surge_multiple_threshold": 1.5, # 急放量区间量比阈值（倍）
    # "shrink_slope_threshold": -3.0,  # 急缩量斜率阈值（%/分）
    # "shrink_multiple_threshold": 0.65, # 急缩量区间量比阈值（倍）
    # "match_mode": "AND",             # AND / OR
    # "cooldown_minutes": 5,           # 同标的同方向冷却分钟数
    # "cold_start_minutes": 5,         # 开盘冷启动保护分钟数（09:30-09:34不触发）
}
