import io
import json
import unittest
from unittest.mock import patch

import daily_scanner as ds
import intraday_minute_monitor as imm
from aaa_core import ohlc_guard as og
import sync_daily_minutes as sdm


class _FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class P1DatasourceHardeningTest(unittest.TestCase):
    def test_ohlc_guard(self) -> None:
        self.assertTrue(og.is_valid_ohlc(10.0, 10.5, 9.8, 10.2))
        self.assertFalse(og.is_valid_ohlc(0.0, 10.5, 9.8, 10.2))
        self.assertFalse(og.is_valid_ohlc(10.0, 9.9, 9.8, 10.2))
        self.assertFalse(og.is_valid_ohlc(10.0, 10.5, 10.3, 10.2))
        kept, dropped = og.filter_valid_ohlc_bars([
            {"open": 10, "high": 11, "low": 9, "close": 10.5},
            {"open": 10, "high": 9, "low": 9.5, "close": 10.5},
        ])
        self.assertEqual(len(kept), 1)
        self.assertEqual(dropped, 1)

    def test_fetch_a_quotes_falls_back_to_sina(self) -> None:
        sina_body = 'var hq_str_sz000001="平安测试,10.00,10.00,10.50,10.60,9.90,10.49,10.50,1000000,10300000.00,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,2026-12-23,15:00:00,00";'

        def fake_urlopen(req, timeout=8, context=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "qt.gtimg.cn" in url:
                raise ConnectionError("tencent down")
            return _FakeResp(sina_body.encode("gbk"))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = imm.fetch_a_quotes(["sz000001"])
        self.assertIn("sz000001", res)
        self.assertAlmostEqual(res["sz000001"]["price"], 10.50)
        self.assertAlmostEqual(res["sz000001"]["pct"], 5.0)
        self.assertTrue(res["sz000001"]["vwap_valid"])

    def test_fetch_us_overnight_falls_back_to_sina(self) -> None:
        sina_us = (
            'var hq_str_gb_nvda="英伟达,140.00,2.35,2026-12-23 05:00:00";\n'
            'var hq_str_gb_qqq="QQQ,520.00,-0.45,2026-12-23 05:00:00";\n'
        )

        def fake_urlopen(req, timeout=8, context=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "qt.gtimg.cn" in url:
                raise ConnectionError("tencent down")
            return _FakeResp(sina_us.encode("gbk"))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            r1 = imm.fetch_us_overnight()
            r2 = ds.fetch_us_overnight()
        self.assertAlmostEqual(r1["NVDA"], 2.35)
        self.assertAlmostEqual(r2["QQQ"], -0.45)

    def test_fetch_market_overview_uses_tencent_primary_even_when_em_down(self) -> None:
        def fake_urlopen(req, timeout=8, context=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "push2his.eastmoney.com" in url:
                raise ConnectionError("eastmoney blocked")
            tx = url.split("param=")[1].split(",")[0]
            qt_arr = [""] * 40
            qt_arr[30] = "20261223150000"
            qt_arr[37] = "50000000"  # 5000亿(单位:万元)
            payload = {
                "data": {
                    tx: {
                        "day": [
                            ["2026-12-22", "100.0", "100.0", "101.0", "99.0", "1000"],
                            ["2026-12-23", "100.0", "102.0", "103.0", "99.5", "1100"],
                        ],
                        "qt": {tx: qt_arr},
                    }
                }
            }
            return _FakeResp(json.dumps(payload).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            ov = sdm.fetch_market_overview("2026-12-23")
        self.assertEqual(len(ov["indices"]), 4)
        self.assertAlmostEqual(ov["indices"][0]["pct"], 2.0)
        self.assertAlmostEqual(ov["turnover_wan_yi"], 1.0)


    def test_intraday_chart_data_day_kline_tencent_primary(self) -> None:
        from aaa_core import intraday_chart_data as icd

        def fake_urlopen(req, timeout=10, context=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "eastmoney.com" in url:
                raise ConnectionError("eastmoney blocked")
            payload = {
                "data": {
                    "sh588170": {
                        "qfqday": [
                            ["2026-12-22", "1.00", "1.02", "1.03", "0.99", "10000"],
                            ["2026-12-22", "1.00", "1.05", "0.90", "0.99", "10000"],  # 脏K线 high<close
                            ["2026-12-23", "1.02", "1.05", "1.06", "1.01", "15000"],
                        ],
                        "qt": {"sh588170": ["", "科创芯片ETF", "588170", "1.05", "1.02"]},
                    }
                }
            }
            return _FakeResp(json.dumps(payload).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = icd.fetch_kline_orderflow("588170", "day", limit=60)
        self.assertTrue(res["ok"])
        self.assertEqual(res["name"], "科创芯片ETF")
        self.assertEqual(len(res["bars"]), 2)
        self.assertAlmostEqual(res["bars"][-1]["c"], 1.05)

    def test_intraday_chart_data_minute_kline_tencent_primary(self) -> None:
        from aaa_core import intraday_chart_data as icd

        def fake_urlopen(req, timeout=10, context=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "eastmoney.com" in url:
                raise ConnectionError("eastmoney blocked")
            payload = {
                "data": {
                    "sz300461": {
                        "m15": [
                            ["202612230945", "20.00", "20.40", "20.50", "19.90", "5000"],
                            ["202612231000", "20.40", "20.80", "20.90", "20.30", "6000"],
                        ],
                        "qt": {"sz300461": ["", "田中精机", "300461", "20.80", "20.00"]},
                    }
                }
            }
            return _FakeResp(json.dumps(payload).encode("utf-8"))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            res = icd.fetch_kline_orderflow("300461.SZ", "15m", limit=60)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["bars"]), 2)
        self.assertEqual(res["bars"][-1]["t"], "2026-12-23 10:00")

if __name__ == "__main__":
    unittest.main()
