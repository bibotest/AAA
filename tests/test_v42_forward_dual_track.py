import json
import os
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

import forward_f8a_engine as f8e
from aaa_core import web_dashboard_builder as wdb


def _make_synthetic_db(db_path: str, days: int = 265, extra_bars=None) -> list[str]:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE daily_bars (symbol TEXT, name TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL, amount REAL)"
    )
    dts = []
    cur = date(2025, 9, 1)
    while len(dts) < days:
        if cur.weekday() < 5:
            dts.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)

    rows = []
    # 中证1000：持续在 MA20 上方
    for i, d in enumerate(dts):
        px = 5000.0 + i * 5.0
        rows.append(("000852.SH", "中证1000", d, px, px * 1.01, px * 0.99, px, 1e8, 1e11))

    # 标的 A（满足 F8-A + D）：前期慢爬构造 Stage2，倒数第 3 天温和点火（+5%，量比 2.2，成交 4 亿，距60低<25%）
    for i, d in enumerate(dts):
        if i < days - 3:
            c = 10.0 + i * 0.03 + (0.08 if i % 2 == 0 else -0.08)
            o, h, l = c * 0.995, c * 1.008, c * 0.99
            v, amt = 1e6, 1.5e8
        elif i == days - 3:
            prev = 10.0 + (i - 1) * 0.03 + (0.08 if (i - 1) % 2 == 0 else -0.08)
            c = prev * 1.05
            o, h, l = prev * 1.005, c * 1.005, prev * 1.0
            v, amt = 2.5e6, 4.5e8
        elif i == days - 2:
            # 次日正常开盘买入，盘中不触发止损
            prev = rows[-1][6]  # previous close
            o, h, l, c = prev * 1.01, prev * 1.03, prev * 0.99, prev * 1.02
            v, amt = 1.8e6, 3.0e8
        else:
            # 再下一天开盘一字跌停后盘中撬板：测试开盘跌停严禁使用 h>l 未来数据提前成交
            prev = rows[-1][6]
            o = prev * 0.90  # 开盘跌停（<= 0.905）且 <= -8%止损线
            h = prev * 0.95  # 下午撬板（h != l）
            l = prev * 0.90
            c = prev * 0.93
            v, amt = 3.0e6, 5.0e8
        rows.append(("000001.SZ", "平安测试", d, o, h, l, c, v, amt))

    if extra_bars:
        rows.extend(extra_bars)
    conn.executemany("INSERT INTO daily_bars VALUES (?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return dts


class V42ForwardDualTrackTest(unittest.TestCase):
    def test_f8a_step_idempotent_and_open_limit_down_no_lookahead(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_p = os.path.join(td, "sim.db")
            dts = _make_synthetic_db(db_p, days=265)
            d_sig, d_buy, d_limdn = dts[-3], dts[-2], dts[-1]

            # Step 1: 在信号日初始化前瞻账户，产出 F8-A 候选与 D 强趋势池
            r1 = f8e.step_dual_track_forward(db_p, td, as_of_date=d_sig, quiet=True)
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["f8a"]["csi1000_above_ma20"])
            self.assertEqual(len(r1["f8a"]["pending_candidates"]), 1)
            self.assertEqual(r1["f8a"]["pending_candidates"][0]["symbol"], "000001.SZ")
            self.assertEqual(len(r1["d_pool"]["latest_picks"]), 1)
            self.assertTrue(r1["d_pool"]["latest_picks"][0]["also_in_f8a"])

            # 幂等性：同日重跑不重复动作
            r1_dup = f8e.step_dual_track_forward(db_p, td, as_of_date=d_sig, quiet=True)
            self.assertEqual(r1_dup["updated_days"], 0)

            # Step 2: 推进至买入日，开盘成交买入
            r2 = f8e.step_dual_track_forward(db_p, td, as_of_date=d_buy, quiet=True)
            self.assertEqual(r2["updated_days"], 1)
            self.assertIn("000001.SZ", r2["f8a"]["positions"])
            self.assertLess(r2["f8a"]["cash"], f8e.INITIAL_CAPITAL)

            # Step 3: 推进至开盘跌停+午后撬板日：开盘不得借 h>l 卖出，盘中撬板后触发盘中止损(intraday_sl)而非开盘 gap_sl
            r3 = f8e.step_dual_track_forward(db_p, td, as_of_date=d_limdn, quiet=True)
            self.assertEqual(len(r3["f8a"]["closed_trades"]), 1)
            tr = r3["f8a"]["closed_trades"][0]
            self.assertEqual(tr["exit_reason"], "intraday_sl")
            self.assertEqual(tr["exec_status"], "gap_unseal_sl")

            # Step 4: 验证复盘台渲染包含 F8-A 与 D 强趋势双面板
            ctx = wdb.collect_local_review_context(td)
            self.assertEqual(ctx["f8a"]["last_date"], d_limdn)
            self.assertEqual(ctx["d_trend"]["latest_date"], d_limdn)
            html = wdb.render_dashboard_html(
                calendar_data={"latest_date": d_limdn, "dates": [], "rows": []},
                fermenting_clusters=[],
                review_ctx=ctx,
                source_status=[],
            )
            self.assertIn("F8-A 量化波段前瞻模拟账户", html)
            self.assertIn("D 强趋势观察池", html)


if __name__ == "__main__":
    unittest.main()
