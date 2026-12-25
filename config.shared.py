"""跨设备配置快照。仅供核对，运行时以本机 config.py 为准。"""
import os

SERVERCHAN_KEY = ""

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DB_PATH = os.path.join(BASE_DIR, "ashare_20y.db")

WATCHLIST_PATH = os.path.join(BASE_DIR, "watchlist.json")

LAST_DATE_PATH = os.path.join(BASE_DIR, "last_pushed_date.txt")

JOURNAL_PATH = os.path.join(BASE_DIR, "signal_journal.csv")

HOLDINGS = [
    {
        "tx_code": "sz300508",
        "name": "维宏股份",
        "us_pair": (),
        "rev_t_gap": 3.5,
        "rev_t_vwap": 2.2,
        "pos_t_vwap": -2.2,
        "stop_pct": -5.0,
        "opened_date": "2026-12-25",
    },
]

SECTORS = [
    ("sh515880", "通信/光模块"),
    ("sh588170", "科创半导体"),
    ("sz159819", "人工智能AI"),
    ("sh516510", "云计算/算力"),
    ("sh562500", "机器人"),
    ("sh512660", "军工"),
    ("sh512880", "证券/大金融"),
    ("sz159992", "创新药"),
    ("sh512890", "红利防守"),
    ("sz159755", "新能源电池"),
]

POSITION_SHARES = {
    "sz300508": 2100,
}

POSITION_WEIGHTS = {
    "sz300508": 39.09,
}
