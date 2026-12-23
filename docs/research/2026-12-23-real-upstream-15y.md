# 15Y Real Upstream Strategy Backtest (2011-01-01 ~ 2026-12-23)
- DB: `ashare_20y.db` | Stocks: 5020 (ex-ST/Index) | Elapsed: 406.1s | Cost: 0.30% RT | Buy: T+1 Open (skip >=+9.5% open)

## Parity Check (Direct `import` of Upstream Sequoia-X Classes vs Vectorized)

## Table 1: Raw Signal Purity (All Signals, Fixed Horizon)
| Strategy | Signals | Days | T+5 Net | T+10 Net | T+20 Net | Win10 | Alpha10 |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| SeqX_HighTightFlag | 15,311 | 2369 | -0.27% | -0.28% | +0.48% | 42.4% | -0.35% |
| SeqX_LimitUpShake | 6,139 | 2537 | -0.05% | -0.35% | -0.36% | 41.1% | -0.47% |
| SeqX_MaVolume | 116,396 | 3801 | +0.09% | +0.35% | +0.75% | 47.6% | +0.17% |
| SeqX_Turtle | 405,776 | 3846 | -0.39% | -0.19% | -0.17% | 43.9% | -0.48% |
| SeqX_UptrendLD | 9,739 | 2334 | -0.47% | -0.25% | +0.06% | 43.1% | -0.51% |
| SeqX_RpsBreakout | 487,921 | 3856 | -0.19% | -0.05% | +0.08% | 44.6% | -0.24% |
| PanWatch_Buy4 | 296,232 | 3852 | -0.20% | -0.02% | +0.18% | 44.4% | -0.20% |
| PanWatch_Add3 | 1,119,847 | 3859 | -0.17% | +0.01% | +0.11% | 45.3% | -0.17% |
| AAA_Swing | 212,759 | 3817 | -0.45% | -0.35% | -0.59% | 42.6% | -0.71% |
| AAA_LowIgnite | 50,204 | 3453 | +0.12% | +0.18% | +0.44% | 45.3% | -0.10% |
| AAA_DragonPB | 33,415 | 3033 | -0.76% | -1.47% | -2.93% | 39.5% | -1.14% |

## Table 2: Real Trading Loop (Daily Top-2 Picks + CSI300>MA20 Gate + MA55/10d-Low Trend Exit)
| Strategy | Trades | AvgHold | NetMean | WinRate | PLR | SumRet% | WorstTrade |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| SeqX_HighTightFlag (Top2+Gate+TrendExit) | 2,329 | 14.2d | +0.57% | 24.6% | 3.43 | +1319% | -23.4% |
| SeqX_LimitUpShake (Top2+Gate+TrendExit) | 2,300 | 18.0d | -2.26% | 26.6% | 1.88 | -5201% | -36.2% |
| SeqX_MaVolume (Top2+Gate+TrendExit) | 3,827 | 15.8d | -0.95% | 26.5% | 2.28 | -3651% | -36.0% |
| SeqX_Turtle (Top2+Gate+TrendExit) | 3,932 | 20.6d | -2.32% | 27.2% | 1.90 | -9138% | -43.5% |
| SeqX_UptrendLD (Top2+Gate+TrendExit) | 1,737 | 10.6d | -3.72% | 23.3% | 1.40 | -6464% | -36.0% |
| SeqX_RpsBreakout (Top2+Gate+TrendExit) | 3,932 | 20.9d | -3.20% | 27.6% | 1.73 | -12591% | -43.5% |
| PanWatch_Buy4 (Top2+Gate+TrendExit) | 3,931 | 20.0d | -0.84% | 29.4% | 2.07 | -3300% | -42.4% |
| PanWatch_Buy4 (Top2+Gate+PW_SL_TP) | 3,931 | 5.8d | -0.30% | 57.4% | 0.68 | -1170% | -43.7% |
| PanWatch_Add3 (Top2+Gate+TrendExit) | 3,932 | 20.5d | -1.68% | 28.5% | 1.96 | -6587% | -43.5% |
| PanWatch_Add3 (Top2+Gate+PW_SL_TP) | 3,932 | 5.4d | -0.21% | 59.9% | 0.64 | -812% | -46.2% |
| AAA_Swing (Top2+Gate+TrendExit) | 3,922 | 21.5d | -2.52% | 27.8% | 1.82 | -9876% | -43.5% |
| AAA_LowIgnite (Top2+Gate+TrendExit) | 3,511 | 19.4d | +0.97% | 31.4% | 2.72 | +3397% | -22.1% |
| AAA_DragonPB (Top2+Gate+TrendExit) | 3,042 | 13.1d | -2.29% | 18.1% | 2.91 | -6962% | -36.3% |
