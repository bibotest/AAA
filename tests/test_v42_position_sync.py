import json
import os
import tempfile
import unittest
from pathlib import Path

from aaa_core import position_history as ph


class V42PositionSyncTest(unittest.TestCase):
    def test_snapshot_overrides_stale_config_and_computes_weighted_cost(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "position_history.json"
            p.write_text(json.dumps({
                "2026-12-23": {
                    "source": "broker_statement_2026-12-23",
                    "accounts": {
                        "A": {"positions": {"sz300508": {"name": "维宏股份", "shares": 800, "cost": 58.4}}},
                        "B": {"positions": {"sz300508": {"name": "维宏股份", "shares": 1100, "cost": 57.866}}},
                    },
                    "positions": {
                        "sz300508": {"name": "维宏股份", "shares": 1900, "weight_pct": 33.27, "opened_date": "2026-12-23"},
                    },
                }
            }, ensure_ascii=False), encoding="utf-8")

            stale_cfg = [{"tx_code": "sz300508", "name": "维宏股份", "stop_pct": -6.0}, {"tx_code": "sh600000", "name": "旧仓"}]
            stale_sh = {"sz300508": 500, "sh600000": 1000}

            holds, shs, wts, warns = ph.load_effective_holdings(stale_cfg, stale_sh, {}, path=p, warn=False)
            self.assertEqual(len(holds), 1)
            self.assertEqual(holds[0]["tx_code"], "sz300508")
            self.assertEqual(holds[0]["shares"], 1900)
            self.assertEqual(holds[0]["stop_pct"], -6.0)
            self.assertAlmostEqual(holds[0]["cost"], 58.0908, places=4)
            self.assertAlmostEqual(holds[0]["cost_stop_8"], round(58.0908 * 0.92, 4), places=4)
            self.assertEqual(shs, {"sz300508": 1900})
            self.assertTrue(any("一致性告警" in w for w in warns))

    def test_build_review_positions_populates_account_weighted_cost(self) -> None:
        hist = {
            "2026-12-23": {
                "accounts": {
                    "A": {"positions": {"sz300461": {"name": "田中精机", "shares": 400, "cost": 53.775}}},
                    "B": {"positions": {"sz300461": {"name": "田中精机", "shares": 1000, "cost": 55.552}}},
                },
                "positions": {
                    "sz300461": {"name": "田中精机", "shares": 1400, "weight_pct": 22.71},
                },
            }
        }
        _, rows = ph.build_review_positions("2026-12-23", [], history=hist)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0]["cost"], 55.0443, places=4)

    def test_fallback_to_config_when_no_history_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "missing.json"
            cfg = [{"tx_code": "sh588170", "name": "科创半导ETF"}]
            holds, shs, _, warns = ph.load_effective_holdings(cfg, {"sh588170": 10000}, {}, path=p, warn=False)
            self.assertEqual(len(holds), 1)
            self.assertEqual(shs["sh588170"], 10000)
            self.assertEqual(warns, [])


    def test_dashboard_holdings_risk_metrics_and_html_render(self) -> None:
        import sqlite3
        from aaa_core import web_dashboard_builder as wdb

        with tempfile.TemporaryDirectory() as td:
            db_p = os.path.join(td, "test.db")
            conn = sqlite3.connect(db_p)
            conn.execute("CREATE TABLE daily_bars (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL)")
            for i in range(60):
                dt = f"2026-10-{(i % 28) + 1:02d}" if i < 28 else (f"2026-11-{(i % 28) + 1:02d}" if i < 56 else f"2026-12-{i - 55:02d}")
                c = 100.0 if i < 55 else 120.0
                h = 125.0 if i == 57 else c
                l = 95.0 if i < 45 else 112.0
                conn.execute("INSERT INTO daily_bars VALUES (?, ?, ?, ?, ?, ?, ?)", ("300508.SZ", dt, c, h, l, c, 1000.0))
            conn.commit()
            conn.close()

            holds = [{"symbol": "sz300508", "name": "维宏股份", "shares": 1000, "cost": 100.0, "weight_pct": 30.0, "opened_date": "2026-11-01"}]
            charts = {"300508": {"periods": {"60s": {"ok": True, "bars": [{"c": 110.0, "pct": -3.5}]}}}}
            wdb.enrich_holdings_risk_metrics(holds, db_path=db_p, charts_map=charts)
            h0 = holds[0]
            self.assertAlmostEqual(h0["cost_stop_8"], 92.0, places=2)
            self.assertAlmostEqual(h0["peak_pnl_pct"], 25.0, places=1)
            self.assertAlmostEqual(h0["pullback_pct"], 12.0, places=1)
            self.assertTrue(any("浮盈回吐" in a for a in h0["risk_alerts"]))
            self.assertTrue(any("破10日低" in a for a in h0["risk_alerts"]))

            html = wdb.render_dashboard_html(
                calendar_data={"latest_date": "2026-12-23", "dates": [], "rows": []},
                fermenting_clusters=[],
                review_ctx={"latest_pos_date": "2026-12-23", "holdings": holds, "watchlist": [], "chi_pool": [], "sync_warnings": []},
                source_status=[],
            )
            self.assertIn("成本 / -8%参考", html)
            self.assertIn("浮盈 (峰值/回吐)", html)


    def test_dashboard_auto_scales_adjusted_db_prices_to_real_basis(self) -> None:
        import sqlite3
        from aaa_core import web_dashboard_builder as wdb

        with tempfile.TemporaryDirectory() as td:
            db_p = os.path.join(td, "adj.db")
            conn = sqlite3.connect(db_p)
            conn.execute("CREATE TABLE daily_bars (symbol TEXT, trade_date TEXT, open REAL, high REAL, low REAL, close REAL, volume REAL)")
            for i in range(60):
                dt = f"2026-10-{(i % 28) + 1:02d}" if i < 28 else (f"2026-11-{(i % 28) + 1:02d}" if i < 56 else f"2026-12-{i - 55:02d}")
                # 库内为 2 倍后复权价：114.0（对应实盘不复权价 57.0）
                conn.execute("INSERT INTO daily_bars VALUES (?, ?, ?, ?, ?, ?, ?)", ("300508.SZ", dt, 114.0, 116.0, 110.0, 114.0, 1000.0))
            conn.commit()
            conn.close()

            holds = [{"symbol": "sz300508", "name": "维宏股份", "shares": 1900, "cost": 58.09, "snap_price": 57.0, "opened_date": "2026-12-01"}]
            wdb.enrich_holdings_risk_metrics(holds, db_path=db_p, charts_map={})
            h0 = holds[0]
            self.assertAlmostEqual(h0["price"], 57.0, places=2)
            self.assertAlmostEqual(h0["ma55_day"], 57.0, places=2)
            self.assertAlmostEqual(h0["l10"], 55.0, places=2)
            self.assertLess(h0["peak_pnl_pct"], 5.0)


if __name__ == "__main__":
    unittest.main()
