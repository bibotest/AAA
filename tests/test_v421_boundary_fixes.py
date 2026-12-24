import json
import math
import os
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import daily_scanner as ds
import forward_f8a_engine as f8e
import intraday_minute_monitor as imm
from aaa_core import ohlc_guard as og
import pandas as pd
from aaa_core import position_history as ph


class V421BoundaryFixesTest(unittest.TestCase):
    def test_empty_snapshot_clears_stale_holdings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "position_history.json"
            hp.write_text(json.dumps({
                "2026-12-23": {"source": "broker", "position_pct": 0.0, "positions": {}}
            }), encoding="utf-8")
            old_h = [{"tx_code": "sz300502", "name": "旧持仓", "shares": 800, "weight_pct": 67.0}]
            with patch.object(imm, "HOLDINGS", old_h), patch.object(imm.cfg, "HOLDINGS", old_h):
                res = imm.sync_holdings_from_history(warn=False, history_path=str(hp))
                self.assertEqual(res, [])
                self.assertEqual(imm.HOLDINGS, [])
            with patch.object(ds, "DB_PATH", str(Path(td) / "sim.db")):
                self.assertEqual(ds.get_pos_weights(), {})

    def test_auto_snapshot_preserves_prev_cost(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hp = Path(td) / "position_history.json"
            hp.write_text(json.dumps({
                "2026-12-23": {
                    "source": "broker_confirmed",
                    "position_pct": 30.0,
                    "positions": {
                        "sz300461": {"name": "田中精机", "shares": 500, "weight_pct": 30.0, "cost": 50.1234}
                    },
                }
            }), encoding="utf-8")
            ok = ph.ensure_today_snapshot_from_config(
                "2026-12-24",
                config_holdings=[{"tx_code": "sz300461", "name": "田中精机", "shares": 500, "weight_pct": 30.0}],
                path=hp,
                bj_today="2026-12-24",
            )
            self.assertTrue(ok)
            hist = json.loads(hp.read_text(encoding="utf-8"))
            snap24 = hist["2026-12-24"]
            self.assertTrue(snap24["auto_inherited"])
            self.assertFalse(snap24["confirmed"])
            self.assertAlmostEqual(snap24["positions"]["sz300461"]["cost"], 50.1234)

    def test_corrupted_f8a_state_never_resets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_p = os.path.join(td, "sim.db")
            conn = sqlite3.connect(db_p)
            conn.execute("CREATE TABLE daily_bars (symbol TEXT, name TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
            conn.execute("INSERT INTO daily_bars VALUES ('000852.SH','中证1000','2026-12-23',6000,6010,5990,6000,1e8,1e11)")
            conn.commit()
            conn.close()

            bad_p = Path(td) / f8e.F8A_STATE_FILE
            bad_p.write_text("{corrupted json!!!", encoding="utf-8")
            res = f8e.step_dual_track_forward(db_p, td, quiet=True)
            self.assertFalse(res["ok"])
            self.assertEqual(bad_p.read_text(encoding="utf-8"), "{corrupted json!!!")

    def test_limit_down_unseal_never_fills_above_high(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_p = os.path.join(td, "sim.db")
            conn = sqlite3.connect(db_p)
            conn.execute("CREATE TABLE daily_bars (symbol TEXT, name TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)")
            dts = []
            cur = date(2025, 9, 1)
            while len(dts) < 265:
                if cur.weekday() < 5:
                    dts.append(cur.strftime("%Y-%m-%d"))
                cur += timedelta(days=1)
            rows = [("000852.SH", "中证1000", d, 5000 + i * 5, 5050 + i * 5, 4950 + i * 5, 5000 + i * 5, 1e8, 1e11) for i, d in enumerate(dts)]
            for i, d in enumerate(dts):
                if i < 262:
                    c = 10.0 + i * 0.03 + (0.08 if i % 2 == 0 else -0.08)
                    rows.append(("000001.SZ", "测试股", d, c * 0.995, c * 1.008, c * 0.99, c, 1e6, 1.5e8))
                elif i == 262:
                    prev = 10.0 + 261 * 0.03 - 0.08
                    c = prev * 1.05
                    rows.append(("000001.SZ", "测试股", d, prev * 1.005, c * 1.005, prev, c, 2.5e6, 4.5e8))
                elif i == 263:
                    prev = (10.0 + 261 * 0.03 - 0.08) * 1.05
                    rows.append(("000001.SZ", "测试股", d, prev * 1.01, prev * 1.03, prev * 0.99, prev * 1.02, 1.8e6, 3.0e8))
                else:
                    # 模拟跳空跌停开盘且全天最高价仍低于 -8% 止损线
                    prev = (10.0 + 261 * 0.03 - 0.08) * 1.05 * 1.02
                    o = prev * 0.90
                    h = prev * 0.905  # 仍低于 entry_px * 0.92
                    rows.append(("000001.SZ", "测试股", d, o, h, o, o * 1.002, 3.0e6, 5.0e8))
            conn.executemany("INSERT INTO daily_bars VALUES (?,?,?,?,?,?,?,?,?)", rows)
            conn.commit()
            conn.close()

            f8e.step_dual_track_forward(db_p, td, as_of_date=dts[-3], quiet=True)
            f8e.step_dual_track_forward(db_p, td, as_of_date=dts[-2], quiet=True)
            r3 = f8e.step_dual_track_forward(db_p, td, as_of_date=dts[-1], quiet=True)
            tr = r3["f8a"]["closed_trades"][0]
            day_high = ((10.0 + 261 * 0.03 - 0.08) * 1.05 * 1.02) * 0.905
            self.assertLessEqual(tr["exit_px"], round(day_high, 4))
            self.assertEqual(tr["exec_status"], "gap_unseal_sl")

    def test_ohlc_guard_rejects_nan_inf(self) -> None:
        self.assertFalse(og.is_valid_ohlc(float("nan"), 10.0, 9.0, 9.5))
        self.assertFalse(og.is_valid_ohlc(10.0, float("inf"), 9.0, 9.5))
        self.assertFalse(og.is_valid_ohlc(10.0, 11.0, float("-inf"), 9.5))

    def test_pure_up_rsi_blocks_otherwise_eligible_breakout(self) -> None:
        # 两组均满足 220 日、成交额、放量、涨幅和均线条件，仅对照组有回落。
        for oscillation, eligible in ((0.0, False), (0.08, True)):
            with self.subTest(oscillation=oscillation):
                c = [10.0 + i * 0.03 + (-1) ** i * oscillation for i in range(262)]
                c.append(c[-1] * 1.04)
                df = pd.DataFrame({
                    "trade_date": pd.bdate_range("2025-01-01", periods=len(c)).strftime("%Y-%m-%d"),
                    "open": c, "high": [x * 1.01 for x in c], "low": [x * 0.99 for x in c],
                    "close": c, "volume": [1e6] * (len(c) - 1) + [2e6], "amount": [3e8] * len(c),
                })
                ind = f8e._compute_stock_indicators(df)
                self.assertEqual(bool(ind["f8a_sig"][-1]), eligible)
                self.assertEqual(bool(ind["d_sig"][-1]), eligible)

    def test_suppress_rev_t_for_bullish_volume_breakout(self) -> None:
        state_up_vol = {"last_alert": {"structure_sz300508_UP_VOLUME": 1700000000.0}}
        state_up_only = {"last_alert": {"structure_sz300508_UP": 1700000000.0}}
        state_empty = {"last_alert": {}}

        self.assertTrue(imm.should_suppress_rev_t_for_breakout(state_up_vol, "sz300508", allow_pos_t=True))
        self.assertFalse(imm.should_suppress_rev_t_for_breakout(state_up_vol, "sz300508", allow_pos_t=False))
        self.assertFalse(imm.should_suppress_rev_t_for_breakout(state_up_only, "sz300508", allow_pos_t=True))
        self.assertFalse(imm.should_suppress_rev_t_for_breakout(state_empty, "sz300508", allow_pos_t=True))
        self.assertFalse(imm.should_suppress_rev_t_for_breakout(state_up_vol, "sz300461", allow_pos_t=True))


if __name__ == "__main__":
    unittest.main()
