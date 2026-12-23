# 3-Market Data Source Benchmark (2026-12-23 23:08:11)
- Installed SDKs: tickflow=YES, adata=YES, akshare=YES, baostock=YES, yfinance=YES

| Mkt | Type | Source | Repo Ref | Success | Avg Latency | Max Diff vs Median | Integrity / Error |
| :--- | :--- | :--- | :--- | ---: | ---: | ---: | :--- |
| CN | RT | Tencent_qt | AAA/UZI/PanWatch | 6/6 | 175ms | 0.000% | ok |
| CN | RT | Sina_hq | PanWatch | 6/6 | 125ms | 0.000% | ok |
| CN | RT | Eastmoney_push2 | AAA/UZI/PanWatch | 0/6 | - | - | RemoteDisconnected:Remote end closed connection withou |
| CN | RT | Yahoo_v8 | UZI/PanWatch | 6/6 | 459ms | 0.000% | ok |
| CN | RT | adata_rt | adata | 0/6 | - | - | IndexError:single positional indexer is out-of |
| CN | KL | TickFlow_qfq | AAA | 6/6 | 416ms | 0.000% | bad=0 |
| CN | KL | Eastmoney_kline | AAA/UZI | 0/6 | - | - | RemoteDisconnected:Remote end closed connection withou |
| CN | KL | Tencent_kline | UZI_fallback | 6/6 | 179ms | 0.000% | bad=0 |
| CN | KL | Yahoo_kline | UZI/PanWatch | 6/6 | 430ms | 0.000% | bad=4 |
| CN | KL | adata_kline | adata | 0/6 | - | - | IndexError:list index out of range |
| CN | KL | baostock_kline | Sequoia-X/TA | 6/6 | 231ms | 0.000% | bad=0 |
| CN | KL | akshare_kline | Sequoia-X/PW/UZI/TA | 0/6 | - | - | AttributeError:stock_zh_a_hist 已在 1.20.46 更名为 stoc |
| CN | KL | yfinance_kline | UZI/PanWatch | 6/6 | 372ms | 0.000% | bad=4 |
| HK | RT | Tencent_qt_HK | UZI/PanWatch | 6/6 | 152ms | 0.000% | ok |
| HK | RT | Sina_hq_HK | PanWatch | 6/6 | 119ms | 0.000% | ok |
| HK | RT | Eastmoney_HK | UZI/PanWatch | 0/6 | - | - | RemoteDisconnected:Remote end closed connection withou |
| HK | RT | Yahoo_v8_HK | UZI/PanWatch | 6/6 | 385ms | 0.000% | ok |
| HK | KL | Eastmoney_KL_HK | UZI/PanWatch | 0/6 | - | - | RemoteDisconnected:Remote end closed connection withou |
| HK | KL | Tencent_KL_HK | UZI_fallback | 6/6 | 179ms | 0.000% | bad=0 |
| HK | KL | Yahoo_KL_HK | UZI/PanWatch | 6/6 | 317ms | 0.000% | bad=0 |
| HK | KL | akshare_KL_HK | PanWatch/UZI | 0/6 | - | - | AttributeError:stock_hk_hist 已在 1.20.46 更名为 stock_ |
| HK | KL | yfinance_KL_HK | PanWatch/UZI | 6/6 | 181ms | 0.000% | bad=0 |
| US | RT | Tencent_qt_US | AAA/PanWatch | 6/6 | 152ms | 0.015% | ok |
| US | RT | Sina_hq_US | PanWatch | 6/6 | 116ms | 0.044% | ok |
| US | RT | Eastmoney_US | PanWatch | 0/6 | - | - | RemoteDisconnected:Remote end closed connection withou |
| US | RT | Yahoo_v8_US | UZI/PanWatch | 6/6 | 363ms | 0.018% | ok |
| US | KL | Eastmoney_KL_US | PanWatch | 0/6 | - | - | RemoteDisconnected:Remote end closed connection withou |
| US | KL | Tencent_KL_US | Tencent | 6/6 | 179ms | 0.017% | bad=0 |
| US | KL | Yahoo_KL_US | UZI/PanWatch | 6/6 | 373ms | 0.033% | bad=0 |
| US | KL | akshare_KL_US | PanWatch | 0/6 | - | - | AttributeError:stock_us_hist 已在 1.20.46 更名为 stock_ |
| US | KL | yfinance_KL_US | PanWatch/UZI | 6/6 | 218ms | 0.044% | bad=0 |
