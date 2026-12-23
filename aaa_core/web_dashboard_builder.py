#!/usr/bin/env python3
"""
V4.0 本地网页版复盘台生成器（输出单文件自包含 review_dashboard.html）。

内置 5 大模块：
  1) 20 日东财概念板块热度日历（7 档色阶矩阵 + 持仓/池哥哥池板块自动高亮 + 悬停详情）
  2) 正在发酵热点雷达（多源聚合卡片 + 正在升温 Δ1h +N + 独立报道数 + 命中持仓）
  3) 个股量价图表（全周期：15s/60s/300s 逐笔分时 + 1m/5m/15m/30m/60m/日K/周K/月K + 红买绿卖金额堆叠柱（方向估算） + 滚轮缩放/拖拽平移 + MA55 生命线）
  4) 今日持仓与观察池（自动读取 position_history.json / watchlist.json / chi_pool.json）
  5) 数据源健康监控（东财 / 财联社 / 海外 RSS / X List 预留位状态）
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from typing import Any

BJ_TZ = timezone(timedelta(hours=8))


def _load_json_safe(path: str, default: Any) -> Any:
    if not path or not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def re_date(s: str) -> bool:
    return len(s) == 10 and s[4] == "-" and s[7] == "-" and s[:4].isdigit()


def collect_local_review_context(repo_dir: str) -> dict[str, Any]:
    """从 AAA 仓库本地文件安全读取今日持仓、观察池、池哥哥池及最新复盘摘要。"""
    pos_hist = _load_json_safe(os.path.join(repo_dir, "position_history.json"), {})
    watchlist = _load_json_safe(os.path.join(repo_dir, "watchlist.json"), {})
    chi_pool = _load_json_safe(os.path.join(repo_dir, "chi_pool.json"), {})

    latest_pos_date = ""
    holdings: list[dict[str, Any]] = []
    account_summary: dict[str, Any] = {}
    if isinstance(pos_hist, dict) and pos_hist:
        valid_dates = sorted(k for k in pos_hist.keys() if re_date(k))
        if valid_dates:
            latest_pos_date = valid_dates[-1]
            snap = pos_hist.get(latest_pos_date) or {}
            if isinstance(snap, dict):
                for k in ("total_assets", "market_value", "cash", "position_pct", "note"):
                    if k in snap:
                        account_summary[k] = snap[k]
            weighted_cost: dict[str, tuple[float, int]] = {}
            if isinstance(snap, dict) and isinstance(snap.get("accounts"), dict):
                for acc in snap["accounts"].values():
                    if not isinstance(acc, dict) or not isinstance(acc.get("positions"), dict):
                        continue
                    for asym, ainfo in acc["positions"].items():
                        if not isinstance(ainfo, dict):
                            continue
                        sh = int(ainfo.get("shares") or ainfo.get("qty") or 0)
                        co = float(ainfo.get("cost") or 0.0)
                        if sh > 0 and co > 0:
                            prev_amt, prev_sh = weighted_cost.get(asym, (0.0, 0))
                            weighted_cost[asym] = (prev_amt + co * sh, prev_sh + sh)
            pos_dict = snap.get("positions") if isinstance(snap, dict) and "positions" in snap else snap
            if isinstance(pos_dict, dict):
                for sym, info in pos_dict.items():
                    if not isinstance(info, dict):
                        continue
                    shares = int(info.get("shares") or info.get("qty") or 0)
                    if shares <= 0:
                        continue
                    cost_val = float(info.get("cost") or 0.0)
                    if cost_val <= 0 and sym in weighted_cost and weighted_cost[sym][1] > 0:
                        cost_val = round(weighted_cost[sym][0] / weighted_cost[sym][1], 4)
                    first_seen = str(info.get("opened_date") or "").strip()
                    if not first_seen:
                        for vd in valid_dates:
                            vp = (pos_hist.get(vd) or {}).get("positions") or {}
                            if isinstance(vp.get(sym), dict) and int(vp[sym].get("shares") or 0) > 0:
                                first_seen = vd
                                break
                    holdings.append({
                        "symbol": sym,
                        "name": str(info.get("name") or sym),
                        "shares": shares,
                        "cost": cost_val,
                        "cost_stop_8": round(cost_val * 0.92, 4) if cost_val > 0 else None,
                        "weight_pct": float(info.get("weight_pct") or 0.0),
                        "snap_date": latest_pos_date,
                        "snap_price": round(
                            (float(account_summary.get("total_assets") or 0.0) * float(info.get("weight_pct") or 0.0) / 100.0) / shares,
                            4,
                        ) if (float(account_summary.get("total_assets") or 0.0) > 0 and float(info.get("weight_pct") or 0.0) > 0 and shares > 0) else 0.0,
                        "opened_date": str(info.get("opened_date") or ""),
                        "since_date": first_seen,
                    })

    wl_items: list[dict[str, Any]] = []
    if isinstance(watchlist, dict):
        candidates: list[Any] = []
        for key in ("candidates", "swing_candidates", "resonance3_candidates", "stocks", "items", "core_trend_states"):
            val = watchlist.get(key)
            if isinstance(val, list) and val:
                candidates = val
                break
        for c in candidates[:15]:
            if isinstance(c, dict):
                wl_items.append({
                    "symbol": str(c.get("tx_code") or c.get("symbol") or c.get("code") or ""),
                    "name": str(c.get("name") or ""),
                    "strategy": str(c.get("strategy") or c.get("signal") or c.get("state") or c.get("reason") or ""),
                    "score": c.get("score") or "",
                })
    elif isinstance(watchlist, list):
        for c in watchlist[:15]:
            if isinstance(c, dict):
                wl_items.append({
                    "symbol": str(c.get("tx_code") or c.get("symbol") or c.get("code") or ""),
                    "name": str(c.get("name") or ""),
                    "strategy": str(c.get("strategy") or c.get("signal") or c.get("state") or ""),
                    "score": c.get("score") or "",
                })

    chi_items: list[dict[str, Any]] = []
    chi_raw = chi_pool.get("stocks") if isinstance(chi_pool, dict) and "stocks" in chi_pool else chi_pool
    if isinstance(chi_raw, dict):
        for sym, info in chi_raw.items():
            if isinstance(info, dict) and info.get("name"):
                chi_items.append({
                    "symbol": str(info.get("tx_code") or info.get("symbol") or sym),
                    "name": str(info.get("name")),
                    "theme": str(info.get("theme") or info.get("sector") or ""),
                })
    elif isinstance(chi_raw, list):
        for info in chi_raw:
            if isinstance(info, dict) and info.get("name"):
                chi_items.append({
                    "symbol": str(info.get("tx_code") or info.get("symbol") or info.get("code") or ""),
                    "name": str(info.get("name")),
                    "theme": str(info.get("theme") or info.get("sector") or ""),
                })

    push_count = 0
    mc_dir = os.path.join(repo_dir, "minute_cache")
    if os.path.isdir(mc_dir):
        push_files = sorted(f for f in os.listdir(mc_dir) if f.startswith("wechat_push_log_") and f.endswith(".jsonl"))
        if push_files:
            try:
                with open(os.path.join(mc_dir, push_files[-1]), "r", encoding="utf-8") as f:
                    push_count = sum(1 for line in f if line.strip())
            except Exception:
                push_count = 0

    sync_warnings: list[str] = []
    try:
        import config as _cfg
        from aaa_core.position_history import load_effective_holdings as _wdb_check_sync
        _, _, _, sync_warnings = _wdb_check_sync(
            getattr(_cfg, "HOLDINGS", []),
            getattr(_cfg, "POSITION_SHARES", {}),
            getattr(_cfg, "POSITION_WEIGHTS", {}),
            path=os.path.join(repo_dir, "position_history.json"),
            warn=False,
        )
    except Exception:
        sync_warnings = []

    f8a_state = _load_json_safe(os.path.join(repo_dir, "f8a_forward_state.json"), {})
    d_trend_pool = _load_json_safe(os.path.join(repo_dir, "d_strong_trend_pool.json"), {})

    return {
        "latest_pos_date": latest_pos_date,
        "account_summary": account_summary,
        "holdings": holdings,
        "watchlist": wl_items,
        "chi_pool": chi_items,
        "push_count": push_count,
        "sync_warnings": sync_warnings,
        "f8a": f8a_state if isinstance(f8a_state, dict) else {},
        "d_trend": d_trend_pool if isinstance(d_trend_pool, dict) else {},
    }


def render_dashboard_html(
    *,
    calendar_data: dict[str, Any],
    fermenting_clusters: list[dict[str, Any]],
    review_ctx: dict[str, Any],
    source_status: list[dict[str, Any]],
    prefetched_charts: dict[str, Any] | None = None,
    built_at: str | None = None,
    serve_mode: bool = False,
) -> str:
    """渲染单文件自包含 HTML 复盘台（零外部 CDN 依赖，离线双击即开）。"""
    now_str = built_at or datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M")
    data_date = calendar_data.get("latest_date") or review_ctx.get("latest_pos_date") or now_str[:10]

    payload = {
        "built_at": now_str,
        "data_date": data_date,
        "serve_mode": serve_mode,
        "calendar": calendar_data,
        "clusters": fermenting_clusters,
        "review": review_ctx,
        "sources": source_status,
        "charts": prefetched_charts or {},
    }
    payload_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>AAA 热点轮动雷达 & 全周期量价复盘台 · {data_date}</title>
<style>
  :root {{
    --bg: #f4f6fb;
    --card: #ffffff;
    --card-border: #e6eaf2;
    --text: #182030;
    --muted: #647087;
    --pill-active: #182030;
    --pill-active-text: #ffffff;
    --up: #d93025;
    --down: #0f9d58;
    --r1: #8b0000; --r1-t: #ffffff;
    --r2: #c62828; --r2-t: #ffffff;
    --r3: #e35d52; --r3-t: #ffffff;
    --r4: #f2a68a; --r4-t: #2b1810;
    --r5: #f8dfa3; --r5-t: #3b2a06;
    --r6: #edf0f5; --r6-t: #475569;
    --r7: #f7f8fb; --r7-t: #94a3b8;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
    background: linear-gradient(180deg, #eef4f9 0%, #f5f7fb 40%, #f8f9fc 100%);
    color: var(--text);
    min-height: 100vh;
  }}
  .wrap {{ max-width: 1400px; margin: 0 auto; padding: 18px 20px 44px; }}
  .topbar {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 12px; margin-bottom: 14px;
  }}
  .brand {{ display: flex; align-items: center; gap: 10px; }}
  .dot {{
    width: 11px; height: 11px; border-radius: 50%;
    background: #10b981; box-shadow: 0 0 0 4px rgba(16,185,129,0.18);
  }}
  .brand h1 {{ margin: 0; font-size: 20px; font-weight: 700; letter-spacing: -0.2px; }}
  .brand .sub {{ font-size: 12.5px; color: var(--muted); }}
  .meta-pills {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
  .pill {{
    background: #ffffff; border: 1px solid var(--card-border); border-radius: 999px;
    padding: 5px 12px; font-size: 12px; color: #334155; font-weight: 500;
  }}
  .pill.warn {{ background: #fef3c7; border-color: #fde68a; color: #92400e; }}
  .pill.ok {{ background: #ecfdf5; border-color: #a7f3d0; color: #065f46; }}
  .btn-refresh {{
    cursor: pointer; background: #182030; color: #fff; border: none; border-radius: 999px;
    padding: 6px 14px; font-size: 12px; font-weight: 600;
  }}

  .nav-tabs {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }}
  .nav-tab {{
    cursor: pointer; border: 1px solid transparent; background: rgba(255,255,255,0.8);
    color: #475569; padding: 8px 16px; border-radius: 999px; font-size: 13.5px; font-weight: 600;
    transition: all 0.15s ease;
  }}
  .nav-tab:hover {{ background: #ffffff; color: var(--text); }}
  .nav-tab.active {{ background: var(--pill-active); color: var(--pill-active-text); box-shadow: 0 4px 12px rgba(24,32,48,0.16); }}

  .panel {{ display: none; }}
  .panel.active {{ display: block; }}

  .card {{
    background: var(--card); border: 1px solid var(--card-border); border-radius: 16px;
    padding: 18px 20px; box-shadow: 0 4px 20px rgba(15,23,42,0.04); margin-bottom: 16px;
  }}
  .card-head {{
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 10px; margin-bottom: 12px;
  }}
  .card-title {{ font-size: 16px; font-weight: 700; margin: 0; }}
  .card-note {{ font-size: 12px; color: var(--muted); }}

  .filter-bar {{ display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; align-items: center; }}
  .chip {{
    cursor: pointer; border: 1px solid #dbe2ee; background: #f8fafc; color: #475569;
    padding: 5px 11px; border-radius: 999px; font-size: 12px; font-weight: 600;
  }}
  .chip:hover {{ border-color: #94a3b8; color: #0f172a; }}
  .chip.active {{ background: #1e293b; color: #fff; border-color: #1e293b; }}
  .chip.blue.active {{ background: #2563eb; border-color: #2563eb; color: #fff; }}

  /* 热度日历 */
  .cal-scroll {{ overflow-x: auto; padding-bottom: 6px; }}
  table.cal {{ border-collapse: separate; border-spacing: 4px; width: 100%; min-width: 900px; }}
  table.cal th {{ font-size: 11.5px; font-weight: 600; color: var(--muted); text-align: center; padding: 4px 2px; white-space: nowrap; }}
  table.cal th:first-child {{ text-align: left; padding-left: 6px; min-width: 170px; }}
  table.cal td.bname {{ font-size: 13px; font-weight: 600; white-space: nowrap; padding: 4px 8px 4px 6px; color: #1e293b; }}
  table.cal td.bname .avg {{ font-size: 11px; font-weight: 500; color: #94a3b8; margin-left: 4px; }}
  table.cal td.bname .htag {{ display: inline-block; margin-left: 5px; padding: 1px 6px; border-radius: 999px; font-size: 10.5px; background: #eff6ff; color: #1d4ed8; border: 1px solid #bfdbfe; }}
  table.cal td.cell {{ text-align: center; font-size: 12px; font-weight: 700; border-radius: 6px; height: 30px; min-width: 44px; cursor: default; transition: transform 0.1s ease; }}
  table.cal td.cell:hover {{ transform: scale(1.08); outline: 2px solid #1e293b; z-index: 2; position: relative; }}
  .r1 {{ background: var(--r1); color: var(--r1-t); }}
  .r2 {{ background: var(--r2); color: var(--r2-t); }}
  .r3 {{ background: var(--r3); color: var(--r3-t); }}
  .r4 {{ background: var(--r4); color: var(--r4-t); }}
  .r5 {{ background: var(--r5); color: var(--r5-t); }}
  .r6 {{ background: var(--r6); color: var(--r6-t); font-weight: 600; }}
  .r7 {{ background: var(--r7); color: var(--r7-t); font-weight: 500; }}
  .legend {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px; margin-top: 12px; font-size: 11.5px; color: var(--muted); }}
  .leg-item {{ display: inline-flex; align-items: center; gap: 4px; }}
  .leg-box {{ width: 16px; height: 10px; border-radius: 3px; display: inline-block; }}

  /* 发酵卡片 */
  .feed-list {{ display: flex; flex-direction: column; gap: 12px; }}
  .feed-card {{
    border-radius: 16px; padding: 16px 18px; border: 1px solid #e7e2d3;
    background: linear-gradient(135deg, #fffdf7 0%, #f9f5e7 100%);
  }}
  .feed-card.heating {{ border-color: #f3d2a2; background: linear-gradient(135deg, #fffaf0 0%, #f8ecd5 100%); }}
  .feed-card.bearish {{ border-color: #fecaca; background: linear-gradient(135deg, #fff7f7 0%, #fee2e2 100%); }}
  .feed-top {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 8px; font-size: 12px; color: #647087; }}
  .idx-badge {{ background: #f3e8c8; color: #854d0e; font-weight: 700; padding: 2px 8px; border-radius: 999px; }}
  .heat-pill {{ background: #ffedd5; color: #c2410c; font-weight: 700; padding: 2px 9px; border-radius: 999px; }}
  .heat-pill.cool {{ background: #e0f2fe; color: #0369a1; }}
  .impact-pill {{ background: #dc2626; color: #fff; font-weight: 700; padding: 2px 9px; border-radius: 999px; }}
  .impact-pill.bull {{ background: #059669; }}
  .feed-title {{ font-size: 15.5px; font-weight: 700; color: #111827; margin: 0 0 6px; line-height: 1.45; }}
  .feed-summary {{ font-size: 13px; color: #475569; margin: 0 0 10px; line-height: 1.5; }}
  .feed-foot {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; font-size: 12px; color: #475569; }}
  .tag-cat {{ background: #e6f4ea; color: #137333; padding: 2px 9px; border-radius: 999px; font-weight: 600; }}
  .tag-hold {{ background: #fee2e2; color: #b91c1c; padding: 2px 9px; border-radius: 999px; font-weight: 700; }}
  .feed-foot a {{ color: #1d4ed8; text-decoration: none; font-weight: 600; }}
  .feed-sources {{ margin-top: 8px; padding-top: 8px; border-top: 1px dashed rgba(100,116,139,0.22); font-size: 11.5px; color: #64748b; }}

  /* 个股量价图表 */
  .chart-toolbar {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 10px; margin-bottom: 10px;
  }}
  .chart-input-group {{ display: flex; align-items: center; gap: 6px; }}
  .code-input {{
    border: 1px solid #cbd5e1; border-radius: 999px; padding: 5px 12px; width: 140px;
    font-size: 13px; outline: none;
  }}
  .code-input:focus {{ border-color: #2563eb; }}
  .chart-summary {{
    display: flex; flex-wrap: wrap; gap: 14px; align-items: center;
    background: #f8fafc; border: 1px solid #e6eaf2; border-radius: 12px;
    padding: 8px 14px; margin-bottom: 10px; font-size: 12.5px;
  }}
  .c-up {{ color: var(--up); font-weight: 700; }}
  .c-down {{ color: var(--down); font-weight: 700; }}
  .canvas-wrap {{
    position: relative; width: 100%; height: 520px; border: 1px solid #e6eaf2;
    border-radius: 12px; background: #ffffff; overflow: hidden; cursor: crosshair;
    user-select: none;
  }}
  canvas#kline-canvas {{ width: 100%; height: 100%; display: block; }}
  .crosshair-bar {{
    margin-top: 8px; padding: 8px 12px; border-radius: 10px; background: #f8fafc;
    border: 1px solid #e6eaf2; font-size: 12.5px; color: #334155;
    display: flex; flex-wrap: wrap; gap: 12px; font-variant-numeric: tabular-nums;
  }}
  .zoom-hint {{ font-size: 11.5px; color: #94a3b8; margin-left: auto; }}

  .grid-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 16px; }}
  table.simple {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  table.simple th, table.simple td {{ text-align: left; padding: 8px 10px; border-bottom: 1px solid #eef2f7; }}
  table.simple th {{ color: var(--muted); font-size: 12px; font-weight: 600; }}
  .status-ok {{ color: #059669; font-weight: 700; }}
  .status-fail {{ color: #dc2626; font-weight: 700; }}
  .status-wait {{ color: #d97706; font-weight: 600; }}
  .empty {{ text-align: center; color: var(--muted); padding: 32px 12px; font-size: 13.5px; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="brand">
      <span class="dot"></span>
      <div>
        <h1>AAA 热点轮动雷达 & 全周期量价复盘台</h1>
        <div class="sub">东方财富 20 日概念轮动 · 多源发酵情报 · 全周期红买绿卖金额拆解</div>
      </div>
    </div>
    <div class="meta-pills" id="meta-pills"></div>
  </div>

  <div class="nav-tabs">
    <button class="nav-tab active" data-tab="calendar">20 日轮动日历</button>
    <button class="nav-tab" data-tab="ferment">正在发酵热点</button>
    <button class="nav-tab" data-tab="kline">个股分时与全周期 K 线</button>
    <button class="nav-tab" data-tab="review">今日持仓与观察池</button>
    <button class="nav-tab" data-tab="sources">数据源状态</button>
  </div>

  <section id="tab-calendar" class="panel active">
    <div class="card">
      <div class="card-head">
        <h2 class="card-title">近 20 日概念板块热度日历</h2>
        <span class="card-note">行 = 东方财富概念板块（已剔除大杂烩）· 按 20 日均排名排序 · 格内数字 = 当日综合排名</span>
      </div>
      <div class="filter-bar" id="cal-filters">
        <button class="chip active" data-filter="all">全部主线</button>
        <button class="chip" data-filter="holdings">仅看持仓/池哥哥相关</button>
        <button class="chip" data-filter="top15">最新一日 Top 15</button>
      </div>
      <div class="cal-scroll" id="cal-container"></div>
      <div class="legend">
        <span>排名色阶：</span>
        <span class="leg-item"><i class="leg-box r1"></i>1–3</span>
        <span class="leg-item"><i class="leg-box r2"></i>4–6</span>
        <span class="leg-item"><i class="leg-box r3"></i>7–10</span>
        <span class="leg-item"><i class="leg-box r4"></i>11–15</span>
        <span class="leg-item"><i class="leg-box r5"></i>16–25</span>
        <span class="leg-item"><i class="leg-box r6"></i>26–60</span>
        <span class="leg-item"><i class="leg-box r7"></i>60+</span>
      </div>
    </div>
  </section>

  <section id="tab-ferment" class="panel">
    <div class="card">
      <div class="card-head">
        <h2 class="card-title">正在发酵 · 多源情报聚类雷达</h2>
        <span class="card-note">按独立报道数、近 1 小时增量（Δ1h）与持仓/利空利好关联综合排序</span>
      </div>
      <div class="filter-bar" id="feed-filters"></div>
      <div class="feed-list" id="feed-list"></div>
    </div>
  </section>

  <section id="tab-kline" class="panel">
    <div class="card">
      <div class="chart-toolbar">
        <div class="filter-bar" style="margin:0" id="symbol-chips"></div>
        <div class="chart-input-group">
          <input id="code-input" class="code-input" placeholder="输入代码如 300508" />
          <button class="chip active" id="btn-load-code">查看</button>
        </div>
      </div>
      <div class="chart-toolbar">
        <div class="filter-bar" style="margin:0" id="period-chips">
          <button class="chip blue" data-p="15s">15秒</button>
          <button class="chip blue active" data-p="60s">60秒</button>
          <button class="chip blue" data-p="300s">300秒</button>
          <span style="color:#cbd5e1">|</span>
          <button class="chip blue" data-p="1m">1分</button>
          <button class="chip blue" data-p="5m">5分</button>
          <button class="chip blue" data-p="15m">15分</button>
          <button class="chip blue" data-p="30m">30分</button>
          <button class="chip blue" data-p="60m">60分</button>
          <button class="chip blue" data-p="day">日K</button>
          <button class="chip blue" data-p="week">周K</button>
          <button class="chip blue" data-p="month">月K</button>
        </div>
        <div class="filter-bar" style="margin:0">
          <button class="chip active" data-vmode="amt">柱高：金额</button>
          <button class="chip" data-vmode="vol">柱高：成交量</button>
          <button class="chip" id="btn-zoom-in">放大 +</button>
          <button class="chip" id="btn-zoom-out">缩小 -</button>
          <button class="chip" id="btn-zoom-reset">重置视野</button>
        </div>
      </div>

      <div class="chart-summary" id="chart-summary">请选择标的查看分时或全周期 K 线</div>
      <div class="canvas-wrap" id="canvas-wrap">
        <canvas id="kline-canvas"></canvas>
      </div>
      <div class="crosshair-bar" id="crosshair-bar">
        <span>移动鼠标悬停任意 K 线查看精确 <b>红买金额 / 绿卖金额 / 占比 / MA55 / 笔数</b></span>
        <span class="zoom-hint">滚轮缩放 · 按住左键拖动平移</span>
      </div>
    </div>
  </section>

  <section id="tab-review" class="panel">
    <div class="card">
      <div class="card-head">
        <h2 class="card-title">当前实盘持仓 · 风控与多周期坐标</h2>
        <span class="card-note" id="pos-date-note"></span>
      </div>
      <div class="cal-scroll" id="holdings-box"></div>
    </div>
    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <h2 class="card-title">F8-A 量化波段前瞻模拟账户（冻结参数）</h2>
          <span class="card-note" id="f8a-note">独立前瞻 · 正常5槽 / 回撤10%限2槽</span>
        </div>
        <div id="f8a-box"></div>
      </div>
      <div class="card">
        <div class="card-head">
          <h2 class="card-title">D 强趋势观察池（Close ≤ MA20×1.15）</h2>
          <span class="card-note" id="dtrend-note">独立人工观察 · 不混入 F8-A</span>
        </div>
        <div id="dtrend-box"></div>
      </div>
    </div>
    <div class="grid-2">
      <div class="card">
        <div class="card-head">
          <h2 class="card-title">明日观察池（watchlist.json）</h2>
          <span class="card-note" id="wl-note"></span>
        </div>
        <div id="watchlist-box"></div>
      </div>
      <div class="card">
        <div class="card-head">
          <h2 class="card-title">池哥哥策略池（chi_pool.json）</h2>
          <span class="card-note">自动参与板块高亮与新闻关联</span>
        </div>
        <div id="chi-box"></div>
      </div>
    </div>
  </section>

  <section id="tab-sources" class="panel">
    <div class="card">
      <div class="card-head">
        <h2 class="card-title">数据源连通性与配置状态</h2>
        <span class="card-note">配置文件：radar_sources.json（白天配好 X List 或海外 RSS 后把 enabled 改为 true 即可启用）</span>
      </div>
      <div id="sources-box"></div>
    </div>
  </section>
</div>

<script>
const DATA = {payload_json};

function esc(s) {{
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}}
function fmtAmt(yuan) {{
  const v = Number(yuan || 0);
  const abs = Math.abs(v);
  if (abs >= 1e8) return (v / 1e8).toFixed(2) + "亿";
  if (abs >= 1e4) return (v / 1e4).toFixed(1) + "万";
  return v.toFixed(0) + "元";
}}
function fmtVol(lots) {{
  const v = Number(lots || 0);
  if (v >= 1e4) return (v / 1e4).toFixed(1) + "万手";
  return v.toFixed(0) + "手";
}}
function rankClass(r) {{
  if (r <= 3) return "r1";
  if (r <= 6) return "r2";
  if (r <= 10) return "r3";
  if (r <= 15) return "r4";
  if (r <= 25) return "r5";
  if (r <= 60) return "r6";
  return "r7";
}}

// 顶部状态栏
(function renderMeta() {{
  const box = document.getElementById("meta-pills");
  const okSrc = DATA.sources.filter(s => s.ok === true).length;
  const activeSrc = DATA.sources.filter(s => s.ok !== null).length;
  const xPending = DATA.sources.some(s => s.type === "x_list" && s.ok === null);
  let html = `
    <span class="pill">数据日 ${{esc(DATA.data_date)}}</span>
    <span class="pill">更新于 ${{esc(DATA.built_at)}}</span>
    <span class="pill ${{okSrc > 0 ? 'ok' : 'warn'}}">数据源 ${{okSrc}}/${{activeSrc}} 正常</span>
    <span class="pill">近24h 聚合事件 ${{DATA.clusters.length}} 组</span>
  `;
  if (DATA.serve_mode) html += `<span class="pill ok">实时自动保鲜中</span>`;
  if (xPending) html += `<span class="pill warn">X 源待配置（当前国内快讯+板块运行中）</span>`;
  if (DATA.serve_mode) html += `<button class="btn-refresh" onclick="triggerRefresh()">立即刷新数据</button>`;
  box.innerHTML = html;
}})();

async function triggerRefresh() {{
  const btn = document.querySelector(".btn-refresh");
  if (btn) {{ btn.textContent = "刷新中..."; btn.disabled = true; }}
  try {{
    await fetch("/api/refresh", {{ method: "POST" }});
    location.reload();
  }} catch (e) {{
    alert("刷新失败: " + e);
    if (btn) {{ btn.textContent = "立即刷新数据"; btn.disabled = false; }}
  }}
}}

// Tab 切换
document.querySelectorAll(".nav-tab").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll(".nav-tab").forEach(b => b.classList.remove("active"));
    document.querySelectorAll(".panel").forEach(p => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById("tab-" + btn.dataset.tab).classList.add("active");
    if (btn.dataset.tab === "kline") {{
      setTimeout(() => {{ resizeCanvas(); drawChart(); }}, 20);
    }}
  }});
}});

// 1. 热度日历
let calFilter = "all";
function renderCalendar() {{
  const cal = DATA.calendar || {{ dates: [], rows: [] }};
  const container = document.getElementById("cal-container");
  if (!cal.dates || !cal.dates.length || !cal.rows || !cal.rows.length) {{
    container.innerHTML = `<div class="empty">暂无板块日历数据，请先运行：<code>python tools/sync_radar_and_web.py --backfill-days 20</code></div>`;
    return;
  }}
  let rows = cal.rows;
  if (calFilter === "holdings") rows = rows.filter(r => r.matched_holdings && r.matched_holdings.length > 0);
  else if (calFilter === "top15") rows = rows.filter(r => r.latest_rank <= 15);
  if (!rows.length) {{ container.innerHTML = `<div class="empty">当前筛选条件下暂无匹配板块</div>`; return; }}

  let html = `<table class="cal"><thead><tr><th>板块 / 日期</th>`;
  cal.dates.forEach(d => {{ html += `<th>${{esc(d.slice(5))}}</th>`; }});
  html += `</tr></thead><tbody>`;
  rows.forEach(r => {{
    const htag = (r.matched_holdings && r.matched_holdings.length)
      ? `<span class="htag" title="${{esc(r.matched_holdings.join('、'))}}">★ ${{esc(r.matched_holdings[0].split('(')[0])}}</span>` : "";
    html += `<tr><td class="bname">${{esc(r.board_name)}}<span class="avg">均#${{Math.round(r.avg_rank)}}</span>${{htag}}</td>`;
    cal.dates.forEach(d => {{
      const c = r.cells[d];
      if (!c) html += `<td class="cell r7">-</td>`;
      else {{
        const tip = `${{r.board_name}} (${{d}})\\n综合排名: #${{c.rank}}\\n涨跌幅: ${{c.pct >= 0 ? '+' : ''}}${{c.pct}}%\\n成交额: ${{c.amt_yi}}亿`
          + (c.top_stock ? `\\n领涨股: ${{c.top_stock}} (${{c.top_stock_pct >= 0 ? '+' : ''}}${{c.top_stock_pct}}%)` : "");
        html += `<td class="cell ${{rankClass(c.rank)}}" title="${{esc(tip)}}">${{c.rank}}</td>`;
      }}
    }});
    html += `</tr>`;
  }});
  html += `</tbody></table>`;
  container.innerHTML = html;
}}
document.querySelectorAll("#cal-filters .chip").forEach(ch => {{
  ch.addEventListener("click", () => {{
    document.querySelectorAll("#cal-filters .chip").forEach(c => c.classList.remove("active"));
    ch.classList.add("active");
    calFilter = ch.dataset.filter;
    renderCalendar();
  }});
}});
renderCalendar();

// 2. 发酵热点
let feedCat = "全部";
function renderFeedFilters() {{
  const cats = ["全部", "正在升温", "半导体", "AI算力", "AI动态", "全球科技", "A股快讯", "X精选"];
  const bar = document.getElementById("feed-filters");
  bar.innerHTML = cats.map(c => `<button class="chip ${{c === feedCat ? 'active' : ''}}" data-cat="${{esc(c)}}">${{esc(c)}}</button>`).join("");
  bar.querySelectorAll(".chip").forEach(btn => {{
    btn.addEventListener("click", () => {{ feedCat = btn.dataset.cat; renderFeedFilters(); renderFeedList(); }});
  }});
}}
function renderFeedList() {{
  const list = document.getElementById("feed-list");
  let items = DATA.clusters || [];
  if (feedCat === "正在升温") items = items.filter(x => x.is_heating || x.delta_1h > 0);
  else if (feedCat !== "全部") items = items.filter(x => x.category === feedCat || (x.topic_tag && x.topic_tag.includes(feedCat)));
  if (!items.length) {{ list.innerHTML = `<div class="empty">当前分类下暂无发酵事件</div>`; return; }}
  list.innerHTML = items.map((x, idx) => {{
    const cardCls = x.impact_level === "BEARISH" ? "feed-card bearish" : (x.is_heating ? "feed-card heating" : "feed-card");
    const num = String(idx + 1).padStart(2, "0");
    const impactHtml = x.impact_tag ? `<span class="impact-pill ${{x.impact_level === 'BULLISH' ? 'bull' : ''}}">${{esc(x.impact_tag)}}</span>` : "";
    const holdHtml = (x.matched_holdings || []).map(h => `<span class="tag-hold">命中：${{esc(h)}}</span>`).join("");
    const linkHtml = x.url ? `<a href="${{esc(x.url)}}" target="_blank" rel="noopener">原文 ↗</a>` : "";
    return `
      <div class="${{cardCls}}">
        <div class="feed-top">
          <span class="idx-badge">#${{num}}</span>
          <span>发布 ${{esc(x.pub_str)}} · 首次发现 ${{esc(x.first_seen_str)}}</span>
          <span class="heat-pill ${{x.is_heating ? '' : 'cool'}}">${{esc(x.heat_badge)}}</span>
          ${{impactHtml}}
        </div>
        <h3 class="feed-title">${{esc(x.title)}}</h3>
        ${{x.summary ? `<p class="feed-summary">${{esc(x.summary)}}</p>` : ""}}
        <div class="feed-foot">
          <span class="tag-cat">${{esc(x.topic_tag || x.category)}}</span>
          <span>主源：${{esc(x.lead_source)}}</span>
          <span>独立报道 <strong>${{x.independent_sources}}</strong></span>
          <span>热度 <strong>${{x.heat_score}}</strong></span>
          ${{linkHtml}} ${{holdHtml}}
        </div>
        <div class="feed-sources">全部来源 (${{x.report_count}} 条报道)：${{esc((x.sources || []).join(" · "))}}</div>
      </div>`;
  }}).join("");
}}
renderFeedFilters();
renderFeedList();

// 3. 个股全周期 K 线 + 红买绿卖金额堆叠柱（方向估算） + 滚轮缩放 & 拖拽平移
const chartCache = DATA.charts || {{}};
let curCode = Object.keys(chartCache)[0] || "300508";
let curPeriod = "60s";
let volMode = "amt"; // amt | vol
let curSeries = null;
let viewStart = 0;
let viewEnd = 0;
let hoverIdx = -1;
let isDragging = false;
let dragStartX = 0;
let dragStartView = 0;

const canvas = document.getElementById("kline-canvas");
const ctx = canvas.getContext("2d");

function initSymbolChips() {{
  const bar = document.getElementById("symbol-chips");
  const seen = new Set();
  const list = [];
  Object.values(chartCache).forEach(c => {{
    if (!seen.has(c.symbol)) {{ seen.add(c.symbol); list.push({{ code: c.symbol, name: c.name }}); }}
  }});
  ((DATA.review && DATA.review.holdings) || []).forEach(h => {{
    const d = String(h.symbol || "").replace(/\\D/g, "");
    if (d.length === 6 && !seen.has(d)) {{ seen.add(d); list.push({{ code: d, name: h.name }}); }}
  }});
  if (!list.length) {{
    list.push(
      {{ code: "300508", name: "维宏股份" }},
      {{ code: "300461", name: "田中精机" }},
      {{ code: "588170", name: "科创半导ETF" }},
      {{ code: "159952", name: "创业板ETF" }}
    );
  }}
  bar.innerHTML = list.map(it =>
    `<button class="chip ${{it.code === curCode ? 'active' : ''}}" data-code="${{esc(it.code)}}">${{esc(it.name)}} ${{esc(it.code)}}</button>`
  ).join("");
  bar.querySelectorAll(".chip").forEach(btn => {{
    btn.addEventListener("click", () => loadChart(btn.dataset.code, curPeriod));
  }});
}}

async function loadChart(code, period) {{
  const clean = String(code || "").replace(/\\D/g, "");
  if (clean.length !== 6) {{ alert("请输入 6 位 A 股或 ETF 代码"); return; }}
  curCode = clean;
  curPeriod = period;
  document.getElementById("code-input").value = clean;
  initSymbolChips();
  document.querySelectorAll("#period-chips .chip").forEach(b => b.classList.toggle("active", b.dataset.p === period));

  const cached = chartCache[clean] && chartCache[clean].periods && chartCache[clean].periods[period];
  if (cached && cached.ok) {{
    applyChartData(cached);
    return;
  }}

  if (DATA.serve_mode) {{
    document.getElementById("chart-summary").innerHTML = `正在实时拉取 <strong>${{esc(clean)}}</strong> (${{esc(period)}}) ...`;
    try {{
      const resp = await fetch(`/api/kline?code=${{encodeURIComponent(clean)}}&period=${{encodeURIComponent(period)}}`);
      const res = await resp.json();
      if (res && res.ok) {{
        if (!chartCache[clean]) chartCache[clean] = {{ symbol: clean, name: res.name || clean, periods: {{}} }};
        chartCache[clean].periods[period] = res;
        applyChartData(res);
      }} else {{
        curSeries = null;
        document.getElementById("chart-summary").innerHTML = `<span class="status-fail">拉取失败：${{esc((res && res.error) || '无数据')}}</span>`;
        drawChart();
      }}
    }} catch (e) {{
      document.getElementById("chart-summary").innerHTML = `<span class="status-fail">请求失败：${{esc(e)}}</span>`;
    }}
  }} else {{
    curSeries = null;
    document.getElementById("chart-summary").innerHTML =
      `<span class="status-wait">静态 HTML 模式仅预加载了持仓的常用周期（60秒/15分/60分/日K）。要在线切换任意股票与 15秒/5分/30分/周K/月K，请运行：<code>python tools/sync_radar_and_web.py --serve --port 8765 --open</code></span>`;
    drawChart();
  }}
}}

function applyChartData(res) {{
  curSeries = res;
  const n = (res.bars || []).length;
  viewStart = Math.max(0, n - 120);
  viewEnd = n;
  hoverIdx = n - 1;
  const buyPct = ((res.buy_ratio || 0.5) * 100).toFixed(1);
  const sellPct = (100 - Number(buyPct)).toFixed(1);
  const netCls = (res.net_buy_amt || 0) >= 0 ? "c-up" : "c-down";
  const netSign = (res.net_buy_amt || 0) >= 0 ? "+" : "";
  document.getElementById("chart-summary").innerHTML = `
    <span><strong>${{esc(res.name)}} (${{esc(res.symbol)}})</strong></span>
    <span class="pill">${{esc(res.mode_label || res.period)}}</span>
    <span>区间总额 <strong>${{fmtAmt(res.total_amt)}}</strong></span>
    <span>红买 <span class="c-up">${{fmtAmt(res.total_buy_amt)}} (${{buyPct}}%)</span></span>
    <span>绿卖 <span class="c-down">${{fmtAmt(res.total_sell_amt)}} (${{sellPct}}%)</span></span>
    <span>净买 <span class="${{netCls}}">${{netSign}}${{fmtAmt(res.net_buy_amt)}}</span></span>
  `;
  resizeCanvas();
  drawChart();
  if (n > 0) updateCrosshairBar(res.bars[n - 1]);
}}

function resizeCanvas() {{
  const wrap = document.getElementById("canvas-wrap");
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.max(300, wrap.clientWidth) * dpr;
  canvas.height = Math.max(300, wrap.clientHeight) * dpr;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
}}

function drawChart() {{
  const wrap = document.getElementById("canvas-wrap");
  const W = wrap.clientWidth || 900;
  const H = wrap.clientHeight || 520;
  ctx.clearRect(0, 0, W, H);
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, W, H);

  if (!curSeries || !curSeries.bars || !curSeries.bars.length) {{
    ctx.fillStyle = "#94a3b8";
    ctx.font = "14px sans-serif";
    ctx.textAlign = "center";
    ctx.fillText("暂无 K 线数据（点击上方持仓代码，或在 --serve 模式下输入任意代码查询）", W / 2, H / 2);
    return;
  }}

  const bars = curSeries.bars;
  const s = Math.max(0, Math.min(viewStart, bars.length - 1));
  const e = Math.max(s + 1, Math.min(viewEnd, bars.length));
  const vis = bars.slice(s, e);
  const count = vis.length;

  const padL = 12, padR = 72, padT = 18, padB = 26;
  const plotW = W - padL - padR;
  const priceH = Math.floor((H - padT - padB) * 0.66);
  const gapH = 18;
  const volTop = padT + priceH + gapH;
  const volH = H - volTop - padB;

  let minP = Infinity, maxP = -Infinity, maxV = 0;
  vis.forEach(b => {{
    if (b.l < minP) minP = b.l;
    if (b.h > maxP) maxP = b.h;
    if (b.ma55 != null) {{ minP = Math.min(minP, b.ma55); maxP = Math.max(maxP, b.ma55); }}
    const vVal = volMode === "amt" ? b.amt : b.vol;
    if (vVal > maxV) maxV = vVal;
  }});
  if (minP === maxP) {{ minP *= 0.99; maxP *= 1.01; }}
  const pPad = (maxP - minP) * 0.06;
  minP -= pPad; maxP += pPad;
  if (maxV <= 0) maxV = 1;

  const yPrice = p => padT + (maxP - p) / (maxP - minP) * priceH;
  const stepX = plotW / count;
  const barW = Math.max(2, Math.min(14, stepX * 0.68));

  // 网格与价格刻度
  ctx.strokeStyle = "#f1f5f9";
  ctx.lineWidth = 1;
  ctx.fillStyle = "#64748b";
  ctx.font = "11px sans-serif";
  ctx.textAlign = "left";
  for (let i = 0; i <= 5; i++) {{
    const py = padT + (priceH / 5) * i;
    const pVal = maxP - (maxP - minP) * (i / 5);
    ctx.beginPath(); ctx.moveTo(padL, py); ctx.lineTo(W - padR, py); ctx.stroke();
    ctx.fillText(pVal.toFixed(pVal < 5 ? 3 : 2), W - padR + 6, py + 4);
  }}
  // 分隔线
  ctx.strokeStyle = "#e2e8f0";
  ctx.beginPath(); ctx.moveTo(padL, volTop - 6); ctx.lineTo(W - padR, volTop - 6); ctx.stroke();

  // 量能刻度
  for (let i = 0; i <= 2; i++) {{
    const vy = volTop + (volH / 2) * i;
    const vVal = maxV * (1 - i / 2);
    ctx.strokeStyle = "#f1f5f9";
    ctx.beginPath(); ctx.moveTo(padL, vy); ctx.lineTo(W - padR, vy); ctx.stroke();
    ctx.fillStyle = "#64748b";
    ctx.fillText(volMode === "amt" ? fmtAmt(vVal) : fmtVol(vVal), W - padR + 6, vy + 4);
  }}

  // K 线 & 红买绿卖堆叠柱
  vis.forEach((b, i) => {{
    const cx = padL + (i + 0.5) * stepX;
    const isUp = b.c >= b.o;
    const col = isUp ? "#d93025" : "#0f9d58";

    // 影线
    ctx.strokeStyle = col;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(cx, yPrice(b.h));
    ctx.lineTo(cx, yPrice(b.l));
    ctx.stroke();

    // 实体
    const yO = yPrice(b.o), yC = yPrice(b.c);
    const bodyTop = Math.min(yO, yC);
    const bodyH = Math.max(1.2, Math.abs(yC - yO));
    ctx.fillStyle = col;
    ctx.fillRect(cx - barW / 2, bodyTop, barW, bodyH);

    // 堆叠红买(下) + 绿卖(上) 柱
    const totalV = volMode === "amt" ? b.amt : b.vol;
    const totalH = (totalV / maxV) * volH;
    const buyH = totalH * (b.buy_ratio != null ? b.buy_ratio : 0.5);
    const sellH = Math.max(0, totalH - buyH);
    const baseY = volTop + volH;
    // 红买（底部）
    ctx.fillStyle = "#e03e36";
    ctx.fillRect(cx - barW / 2, baseY - buyH, barW, buyH);
    // 绿卖（上方叠加）
    ctx.fillStyle = "#16a34a";
    ctx.fillRect(cx - barW / 2, baseY - buyH - sellH, barW, sellH);

    // 午休分隔标注
    if (b.t === "13:00" || b.t === "13:00:00") {{
      ctx.fillStyle = "#94a3b8";
      ctx.font = "11px sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("午休", cx, volTop - 9);
    }}
  }});

  // 分时 VWAP 黄虚线
  if (vis.some(b => b.vwap != null)) {{
    ctx.save();
    ctx.strokeStyle = "#f59e0b";
    ctx.lineWidth = 1.3;
    ctx.setLineDash([4, 3]);
    ctx.beginPath();
    let started = false;
    vis.forEach((b, i) => {{
      if (b.vwap == null) return;
      const cx = padL + (i + 0.5) * stepX;
      const cy = yPrice(b.vwap);
      if (!started) {{ ctx.moveTo(cx, cy); started = true; }} else ctx.lineTo(cx, cy);
    }});
    ctx.stroke();
    ctx.restore();
  }}

  // MA55 生命线（紫色实线）
  if (vis.some(b => b.ma55 != null)) {{
    ctx.save();
    ctx.strokeStyle = "#7c3aed";
    ctx.lineWidth = 1.6;
    ctx.beginPath();
    let started = false;
    vis.forEach((b, i) => {{
      if (b.ma55 == null) return;
      const cx = padL + (i + 0.5) * stepX;
      const cy = yPrice(b.ma55);
      if (!started) {{ ctx.moveTo(cx, cy); started = true; }} else ctx.lineTo(cx, cy);
    }});
    ctx.stroke();
    ctx.restore();
  }}

  // X 轴时间标签
  ctx.fillStyle = "#64748b";
  ctx.font = "11px sans-serif";
  ctx.textAlign = "center";
  const labelEvery = Math.max(1, Math.floor(count / 8));
  for (let i = 0; i < count; i += labelEvery) {{
    const cx = padL + (i + 0.5) * stepX;
    ctx.fillText(vis[i].t, cx, H - 8);
  }}

  // 十字准星
  if (hoverIdx >= s && hoverIdx < e) {{
    const localI = hoverIdx - s;
    const cx = padL + (localI + 0.5) * stepX;
    const b = vis[localI];
    const cy = yPrice(b.c);
    ctx.save();
    ctx.strokeStyle = "rgba(30,41,59,0.45)";
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(cx, padT); ctx.lineTo(cx, H - padB);
    ctx.moveTo(padL, cy); ctx.lineTo(W - padR, cy);
    ctx.stroke();
    ctx.restore();
  }}
}}

function updateCrosshairBar(b) {{
  if (!b) return;
  const dec = b.c < 5 ? 3 : 2;
  const pctCls = b.pct >= 0 ? "c-up" : "c-down";
  const pctSign = b.pct >= 0 ? "+" : "";
  const bp = ((b.buy_ratio || 0.5) * 100).toFixed(1);
  const sp = (100 - Number(bp)).toFixed(1);
  const net = (b.buy_amt || 0) - (b.sell_amt || 0);
  const netCls = net >= 0 ? "c-up" : "c-down";
  const maTxt = b.ma55 != null ? `<span>MA55 <b style="color:#7c3aed">${{b.ma55.toFixed(dec)}}</b></span>` : "";
  const trTxt = b.trades ? `<span>笔数 <b>${{b.trades}}</b></span>` : "";
  document.getElementById("crosshair-bar").innerHTML = `
    <span>时间 <b>${{esc(b.t)}}</b></span>
    <span>开 <b>${{b.o.toFixed(dec)}}</b></span>
    <span>高 <b>${{b.h.toFixed(dec)}}</b></span>
    <span>低 <b>${{b.l.toFixed(dec)}}</b></span>
    <span>收 <b class="${{pctCls}}">${{b.c.toFixed(dec)}} (${{pctSign}}${{b.pct.toFixed(2)}}%)</b></span>
    <span>总额 <b>${{fmtAmt(b.amt)}}</b></span>
    <span>买 <b class="c-up">${{fmtAmt(b.buy_amt)}} (${{bp}}%)</b> / 卖 <b class="c-down">${{fmtAmt(b.sell_amt)}} (${{sp}}%)</b></span>
    <span>净买 <b class="${{netCls}}">${{net >= 0 ? '+' : ''}}${{fmtAmt(net)}}</b></span>
    ${{maTxt}} ${{trTxt}}
    <span class="zoom-hint">滚轮缩放 · 拖动平移</span>
  `;
}}

function zoomView(factor, anchorRatio = 0.5) {{
  if (!curSeries || !curSeries.bars || !curSeries.bars.length) return;
  const n = curSeries.bars.length;
  const curLen = viewEnd - viewStart;
  const newLen = Math.max(20, Math.min(n, Math.round(curLen * factor)));
  const anchor = viewStart + curLen * anchorRatio;
  let ns = Math.round(anchor - newLen * anchorRatio);
  let ne = ns + newLen;
  if (ns < 0) {{ ns = 0; ne = newLen; }}
  if (ne > n) {{ ne = n; ns = Math.max(0, n - newLen); }}
  viewStart = ns; viewEnd = ne;
  drawChart();
}}

canvas.addEventListener("wheel", ev => {{
  if (!curSeries || !curSeries.bars || !curSeries.bars.length) return;
  ev.preventDefault();
  const rect = canvas.getBoundingClientRect();
  const ratio = Math.max(0, Math.min(1, (ev.clientX - rect.left - 12) / Math.max(1, rect.width - 84)));
  zoomView(ev.deltaY < 0 ? 0.8 : 1.25, ratio);
}}, {{ passive: false }});

canvas.addEventListener("mousedown", ev => {{
  isDragging = true;
  dragStartX = ev.clientX;
  dragStartView = viewStart;
}});
window.addEventListener("mouseup", () => {{ isDragging = false; }});
canvas.addEventListener("mousemove", ev => {{
  if (!curSeries || !curSeries.bars || !curSeries.bars.length) return;
  const rect = canvas.getBoundingClientRect();
  const plotW = Math.max(1, rect.width - 84);
  const count = Math.max(1, viewEnd - viewStart);
  if (isDragging) {{
    const dx = ev.clientX - dragStartX;
    const shift = Math.round(-dx / (plotW / count));
    const n = curSeries.bars.length;
    let ns = Math.max(0, Math.min(n - count, dragStartView + shift));
    viewStart = ns; viewEnd = ns + count;
    drawChart();
    return;
  }}
  const relX = ev.clientX - rect.left - 12;
  const idx = viewStart + Math.floor((relX / plotW) * count);
  if (idx >= viewStart && idx < viewEnd) {{
    hoverIdx = idx;
    drawChart();
    updateCrosshairBar(curSeries.bars[idx]);
  }}
}});

document.querySelectorAll("#period-chips .chip").forEach(btn => {{
  btn.addEventListener("click", () => loadChart(curCode, btn.dataset.p));
}});
document.querySelectorAll("[data-vmode]").forEach(btn => {{
  btn.addEventListener("click", () => {{
    document.querySelectorAll("[data-vmode]").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    volMode = btn.dataset.vmode;
    drawChart();
  }});
}});
document.getElementById("btn-zoom-in").addEventListener("click", () => zoomView(0.75, 0.5));
document.getElementById("btn-zoom-out").addEventListener("click", () => zoomView(1.35, 0.5));
document.getElementById("btn-zoom-reset").addEventListener("click", () => {{
  if (!curSeries) return;
  const n = curSeries.bars.length;
  viewStart = Math.max(0, n - 120); viewEnd = n;
  drawChart();
}});
document.getElementById("btn-load-code").addEventListener("click", () => {{
  loadChart(document.getElementById("code-input").value, curPeriod);
}});
document.getElementById("code-input").addEventListener("keydown", ev => {{
  if (ev.key === "Enter") loadChart(ev.target.value, curPeriod);
}});
window.addEventListener("resize", () => {{ resizeCanvas(); drawChart(); }});

initSymbolChips();
if (chartCache[curCode] && chartCache[curCode].periods) {{
  const firstP = chartCache[curCode].periods["60s"] ? "60s" : Object.keys(chartCache[curCode].periods)[0];
  if (firstP) {{ curPeriod = firstP; applyChartData(chartCache[curCode].periods[firstP]); }}
}}

// 4. 今日持仓与观察池
(function renderReview() {{
  const rv = DATA.review || {{}};
  const acc = rv.account_summary || {{}};
  const accTxt = acc.total_assets ? ` · 总资产 ¥${{Number(acc.total_assets).toLocaleString()}}（仓位 ${{acc.position_pct || '-'}}%）` : "";
  const warnTxt = (rv.sync_warnings && rv.sync_warnings.length) ? " · ⚠️ 跨设备持仓差异已自动以快照为准" : "";
  document.getElementById("pos-date-note").textContent = rv.latest_pos_date
    ? `快照日：${{rv.latest_pos_date}}${{accTxt}} · 今日推送 ${{rv.push_count || 0}} 条${{warnTxt}}` : "未检测到 position_history.json";
  const hBox = document.getElementById("holdings-box");
  if (!rv.holdings || !rv.holdings.length) hBox.innerHTML = `<div class="empty">暂无持仓记录</div>`;
  else {{
    const fmtPx = (v, dec) => (v != null && Number(v) > 0) ? Number(v).toFixed(dec) : "-";
    const fmtMa = (label, val, px, dec) => {{
      if (val == null || Number(val) <= 0) return `<span style="color:#64748b">${{label}}:-</span>`;
      const ok = px > 0 && px >= Number(val);
      return `<span style="color:${{ok ? '#22c55e' : '#ef4444'}}">${{label}}:${{Number(val).toFixed(dec)}}</span>`;
    }};
    hBox.innerHTML = `<table class="simple"><thead><tr><th>标的/仓位</th><th>数量</th><th>券商摊薄成本 / -8%参考</th><th>最新价 / 涨跌</th><th>浮盈 (峰值/回吐)</th><th>多周期MA55 &amp; 10日低</th><th>风控状态</th><th>看图</th></tr></thead><tbody>` +
      rv.holdings.map(h => {{
        const d = String(h.symbol || "").replace(/\\D/g, "");
        const dec = (h.price || h.cost || 10) < 5 ? 3 : 2;
        const costStr = fmtPx(h.cost, dec);
        const stopStr = fmtPx(h.cost_stop_8, dec);
        const wtStr = h.weight_pct > 0 ? ` · ${{Number(h.weight_pct).toFixed(1)}}%` : "";
        const priceStr = fmtPx(h.price, dec);
        const pctStr = h.pct != null ? `<span class="${{h.pct >= 0 ? 'c-up' : 'c-down'}}">${{h.pct >= 0 ? '+' : ''}}${{Number(h.pct).toFixed(2)}}%</span>` : "-";
        let pnlStr = "-";
        if (h.cost > 0 && h.price > 0) {{
          const pnl = (h.price - h.cost) * h.shares;
          const pnlPct = ((h.price / h.cost) - 1) * 100;
          const peakTxt = (h.peak_pnl_pct != null)
            ? `<div style="font-size:11px;color:#94a3b8">峰${{h.peak_pnl_pct >= 0 ? '+' : ''}}${{Number(h.peak_pnl_pct).toFixed(1)}}% / 吐${{Number(h.pullback_pct || 0).toFixed(1)}}%</div>`
            : "";
          pnlStr = `<span class="${{pnl >= 0 ? 'c-up' : 'c-down'}}">${{pnl >= 0 ? '+' : ''}}${{pnl.toFixed(0)}} (${{pnlPct >= 0 ? '+' : ''}}${{pnlPct.toFixed(1)}}%)</span>${{peakTxt}}`;
        }}
        const maHtml = `<div style="font-size:11.5px;line-height:1.45">${{fmtMa('15m', h.ma55_15m, h.price, dec)}} · ${{fmtMa('60m', h.ma55_60m, h.price, dec)}}<br>${{fmtMa('日55', h.ma55_day, h.price, dec)}} · ${{fmtMa('10低', h.l10, h.price, dec)}}</div>`;
        const alerts = (h.risk_alerts && h.risk_alerts.length)
          ? h.risk_alerts.map(a => `<span style="display:inline-block;margin:1px 3px 1px 0;padding:1px 5px;border-radius:4px;background:rgba(148,163,184,.16);font-size:11px">${{esc(a)}}</span>`).join("")
          : `<span style="color:#22c55e;font-size:11.5px">🟢正常</span>`;
        return `<tr><td><strong>${{esc(h.name)}}</strong> <span style="color:#94a3b8;font-size:11.5px">${{esc(d)}}${{wtStr}}</span></td><td>${{h.shares}}</td><td>${{costStr}}<div style="font-size:11px;color:#f59e0b">止:${{stopStr}}</div></td><td>${{priceStr}} ${{pctStr}}</td><td>${{pnlStr}}</td><td>${{maHtml}}</td><td>${{alerts}}</td><td><button class="chip" onclick="jumpToChart('${{d}}')">量价图</button></td></tr>`;
      }}).join("") + `</tbody></table>`;
  }}
  const wBox = document.getElementById("watchlist-box");
  document.getElementById("wl-note").textContent = `共 ${{(rv.watchlist || []).length}} 只`;
  if (!rv.watchlist || !rv.watchlist.length) wBox.innerHTML = `<div class="empty">暂无观察池候选</div>`;
  else {{
    wBox.innerHTML = `<table class="simple"><thead><tr><th>标的</th><th>代码</th><th>策略标签</th><th>看图</th></tr></thead><tbody>` +
      rv.watchlist.map(w => {{
        const d = String(w.symbol || "").replace(/\\D/g, "");
        return `<tr><td><strong>${{esc(w.name)}}</strong></td><td>${{esc(w.symbol)}}</td><td>${{esc(w.strategy || '-')}}</td><td><button class="chip" onclick="jumpToChart('${{d}}')">量价图</button></td></tr>`;
      }}).join("") + `</tbody></table>`;
  }}
  const cBox = document.getElementById("chi-box");
  if (!rv.chi_pool || !rv.chi_pool.length) cBox.innerHTML = `<div class="empty">未加载到 chi_pool.json</div>`;
  else {{
    cBox.innerHTML = `<div class="filter-bar">` +
      rv.chi_pool.map(c => {{
        const d = String(c.symbol || "").replace(/\\D/g, "");
        return `<button class="chip" onclick="jumpToChart('${{d}}')"><strong>${{esc(c.name)}}</strong> ${{esc(c.symbol)}} ${{c.theme ? '· ' + esc(c.theme) : ''}}</button>`;
      }}).join("") + `</div>`;
  }}
  // 4.1 F8-A 量化波段前瞻模拟账户
  const f8Box = document.getElementById("f8a-box");
  const f8 = rv.f8a || {{}};
  if (!f8.last_date) {{
    f8Box.innerHTML = `<div class="empty">暂未生成 f8a_forward_state.json，请运行：<code>python forward_f8a_engine.py</code></div>`;
  }} else {{
    const modeTag = f8.in_throttle
      ? `<span class="pill warn">防守档 · 限${{f8.active_slots || 2}}槽</span>`
      : `<span class="pill ok">正常档 · 限${{f8.active_slots || 5}}槽</span>`;
    const gateTag = f8.csi1000_above_ma20
      ? `<span class="pill ok">中证1000&gt;MA20(开)</span>`
      : `<span class="pill warn">中证1000≤MA20(关)</span>`;
    document.getElementById("f8a-note").textContent = `最新日 ${{f8.last_date}} · 起始 ${{f8.start_date || '-'}} · 独立研究口径`;
    const posEntries = Object.entries(f8.positions || {{}});
    const posHtml = posEntries.length
      ? `<table class="simple"><thead><tr><th>模拟持仓</th><th>入场/现价</th><th>浮盈</th><th>止损/MA55</th><th>状态</th></tr></thead><tbody>` +
        posEntries.map(([sym, p]) => {{
          const d = String(sym).replace(/[^0-9]/g, "");
          const pnl = Number(p.pnl_pct || 0);
          return `<tr><td><button class="chip" onclick="jumpToChart('${{d}}')">${{esc(p.name)}} ${{esc(d)}}</button></td><td>${{Number(p.entry_px).toFixed(2)}} / ${{Number(p.last_close).toFixed(2)}}</td><td><span class="${{pnl >= 0 ? 'c-up' : 'c-down'}}">${{pnl >= 0 ? '+' : ''}}${{pnl.toFixed(2)}}%</span></td><td>${{Number(p.sl_px || 0).toFixed(2)}} / ${{p.ma55 ? Number(p.ma55).toFixed(2) : '-'}}</td><td>${{p.pending_exit ? '🔴明日开盘卖' : `持有${{p.hold_days || 0}}天`}}</td></tr>`;
        }}).join("") + `</tbody></table>`
      : `<div style="font-size:12.5px;color:#64748b;padding:8px 0">当前模拟空仓（现金 ¥${{Number(f8.cash || 0).toLocaleString()}}）</div>`;
    const pend = f8.pending_candidates || [];
    const pendHtml = pend.length
      ? `<div style="margin-top:10px;font-size:12.5px"><strong>明日锁定 Top2 候选：</strong> ` +
        pend.map(c => {{
          const d = String(c.symbol || "").replace(/[^0-9]/g, "");
          return `<button class="chip" onclick="jumpToChart('${{d}}')">${{esc(c.name)}} ${{esc(d)}} (${{Number(c.pct) >= 0 ? '+' : ''}}${{Number(c.pct).toFixed(1)}}%)</button>`;
        }}).join(" ") + `</div>`
      : `<div style="margin-top:10px;font-size:12.5px;color:#64748b">明日 F8-A 候选：0 只${{f8.csi1000_above_ma20 ? '' : '（中证1000门禁关闭）'}}</div>`;
    f8Box.innerHTML = `
      <div class="filter-bar" style="margin-bottom:8px">
        <span class="pill">净值 <strong>${{Number(f8.nav || 1).toFixed(4)}}</strong></span>
        <span class="pill">回撤 <strong>${{Number(f8.drawdown_pct || 0).toFixed(2)}}%</strong></span>
        ${{modeTag}} ${{gateTag}}
        <span class="pill">已平仓 ${{(f8.closed_trades || []).length}} 笔</span>
      </div>
      ${{posHtml}}
      ${{pendHtml}}
    `;
  }}

  // 4.2 D 强趋势观察池（Close <= MA20*1.15）
  const dBox = document.getElementById("dtrend-box");
  const dt = rv.d_trend || {{}};
  const dPicks = dt.latest_picks || [];
  const dStats = dt.stats || {{}};
  if (dt.latest_date) {{
    const s5 = dStats.eval_5d_cnt ? ` · 5日后验(${{dStats.eval_5d_cnt}}笔): 均${{dStats.avg_5d_pct >= 0 ? '+' : ''}}${{dStats.avg_5d_pct}}% 胜${{dStats.win_5d_pct}}%` : "";
    document.getElementById("dtrend-note").textContent = `最新日 ${{dt.latest_date}} · 共 ${{dPicks.length}} 只${{s5}}`;
  }}
  if (!dPicks.length) {{
    dBox.innerHTML = `<div class="empty">${{dt.latest_date ? `${{dt.latest_date}} 当日无满足 D 强趋势条件的标的` : '暂未生成 d_strong_trend_pool.json'}}</div>`;
  }} else {{
    dBox.innerHTML = `<table class="simple"><thead><tr><th>标的</th><th>涨幅</th><th>量比/额</th><th>距MA20 / 60低</th><th>标签</th><th>看图</th></tr></thead><tbody>` +
      dPicks.slice(0, 10).map(c => {{
        const d = String(c.symbol || "").replace(/[^0-9]/g, "");
        const tag = c.also_in_f8a ? `<span class="pill ok">同时命中F8-A</span>` : `<span class="pill">强趋势D</span>`;
        return `<tr><td><strong>${{esc(c.name)}}</strong> <span style="color:#94a3b8;font-size:11.5px">${{esc(d)}}</span></td><td class="c-up">+${{Number(c.pct).toFixed(2)}}%</td><td>${{Number(c.vr20).toFixed(1)}}x / ${{Number(c.amt_yi).toFixed(1)}}亿</td><td>+${{Number(c.ma20_dist_pct).toFixed(1)}}% / +${{Number(c.low60_dist_pct).toFixed(1)}}%</td><td>${{tag}}</td><td><button class="chip" onclick="jumpToChart('${{d}}')">量价图</button></td></tr>`;
      }}).join("") + `</tbody></table>`;
  }}
}})();

function jumpToChart(code) {{
  document.querySelectorAll(".nav-tab").forEach(b => b.classList.toggle("active", b.dataset.tab === "kline"));
  document.querySelectorAll(".panel").forEach(p => p.classList.toggle("active", p.id === "tab-kline"));
  loadChart(code, curPeriod);
}}

// 5. 数据源健康状态
(function renderSources() {{
  const box = document.getElementById("sources-box");
  const rows = DATA.sources || [];
  if (!rows.length) {{ box.innerHTML = `<div class="empty">暂无数据源检测记录</div>`; return; }}
  box.innerHTML = `<table class="simple"><thead><tr><th>数据源</th><th>类型</th><th>状态</th><th>抓取条数</th><th>耗时</th><th>备注</th></tr></thead><tbody>` +
    rows.map(s => {{
      const st = s.ok === true ? `<span class="status-ok">正常</span>`
        : (s.ok === null ? `<span class="status-wait">待配置</span>` : `<span class="status-fail">异常</span>`);
      return `<tr><td><strong>${{esc(s.name)}}</strong></td><td>${{esc(s.type)}}</td><td>${{st}}</td><td>${{s.count}}</td><td>${{s.ms}} ms</td><td>${{esc(s.error || '-')}}</td></tr>`;
    }}).join("") + `</tbody></table>`;
}})();
</script>
</body>
</html>
"""



def _tx_to_db_sym(tx: str) -> tuple[str, bool]:
    s = str(tx or "").strip().lower()
    digits = "".join(ch for ch in s if ch.isdigit())
    if not digits:
        return s.upper(), False
    if s.startswith("sh") or digits.startswith(("5", "6", "9")):
        return f"{digits}.SH", digits.startswith("5")
    return f"{digits}.SZ", digits.startswith("1")


def _calc_ma_from_bars(bars: list[dict[str, Any]] | None, window: int = 55) -> float | None:
    if not bars:
        return None
    last = bars[-1]
    if isinstance(last, dict) and last.get("ma55") is not None:
        try:
            v = float(last["ma55"])
            if v > 0:
                return round(v, 4)
        except Exception:
            pass
    closes = []
    for b in bars:
        if isinstance(b, dict) and b.get("c") is not None:
            try:
                v = float(b["c"])
                if v > 0:
                    closes.append(v)
            except Exception:
                pass
    if len(closes) >= window:
        return round(sum(closes[-window:]) / window, 4)
    return None


def enrich_holdings_risk_metrics(
    holdings: list[dict[str, Any]],
    db_path: str | None = None,
    charts_map: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """为实盘持仓补齐：最新价、-8%止损触发参考价、建仓后最高浮盈与回吐、15m/60m/日MA55、前10日低点与风控状态。"""
    import sqlite3 as _sqlite3

    charts_map = charts_map or {}
    conn = None
    if db_path and os.path.exists(db_path):
        try:
            conn = _sqlite3.connect(db_path)
        except Exception:
            conn = None

    try:
        for h in holdings:
            sym_raw = str(h.get("symbol") or h.get("tx_code") or "")
            digits = "".join(ch for ch in sym_raw if ch.isdigit())
            db_sym, is_etf = _tx_to_db_sym(sym_raw)
            cnode = charts_map.get(digits) or {}
            periods = cnode.get("periods") or {}

            # 1) 最新价与涨跌幅（优先图表最新根，其次本地库）
            price = float(h.get("price") or 0.0)
            pct = h.get("pct")
            for pk in ("60s", "15m", "day"):
                s = periods.get(pk)
                if isinstance(s, dict) and s.get("ok") and s.get("bars"):
                    lb = s["bars"][-1]
                    if price <= 0 and float(lb.get("c") or 0.0) > 0:
                        price = float(lb["c"])
                    if pct is None and lb.get("pct") is not None:
                        pct = float(lb["pct"])
                    if price > 0:
                        break

            # 2) 从本地库读取日线计算 日MA55、前10日低点、建仓后最高价
            ma55_day = _calc_ma_from_bars((periods.get("day") or {}).get("bars"), 55)
            ma55_60m = _calc_ma_from_bars((periods.get("60m") or {}).get("bars"), 55)
            ma55_15m = _calc_ma_from_bars((periods.get("15m") or {}).get("bars"), 55)
            l10 = None
            max_high = None

            if conn is not None:
                table = "etf_daily_bars" if is_etf else "daily_bars"
                try:
                    rows = conn.execute(
                        f"SELECT trade_date, high, low, close FROM {table} WHERE symbol=? ORDER BY trade_date DESC LIMIT 80",
                        (db_sym,),
                    ).fetchall()
                except Exception:
                    rows = []
                if rows:
                    rows.reverse()  # chronological
                    db_last_c = float(rows[-1][3] or 0.0)
                    snap_px = float(h.get("snap_price") or 0.0)
                    if price <= 0 and snap_px > 0:
                        price = snap_px
                    elif price <= 0 and db_last_c > 0:
                        price = db_last_c
                    if pct is None and len(rows) >= 2 and float(rows[-2][3] or 0.0) > 0:
                        pct = round((db_last_c / float(rows[-2][3]) - 1.0) * 100.0, 2)

                    # 优先用同日快照价 vs 库内同日收盘价识别复权系数（偏差>2%）；无同日匹配时仅在超出20cm涨跌(>22%)才兜底折算
                    snap_dt = str(h.get("snap_date") or "").strip()
                    scale = 1.0
                    if snap_px > 0 and snap_dt:
                        same_row = next((r for r in rows if str(r[0]) == snap_dt), None)
                        if same_row and float(same_row[3] or 0.0) > 0:
                            same_c = float(same_row[3])
                            if abs(snap_px / same_c - 1.0) > 0.02:
                                scale = snap_px / same_c
                    if scale == 1.0 and price > 0 and db_last_c > 0 and abs(price / db_last_c - 1.0) > 0.22:
                        scale = price / db_last_c
                    closes = [float(r[3]) * scale for r in rows if r[3] is not None and float(r[3]) > 0]
                    if ma55_day is None and len(closes) >= 55:
                        ma55_day = round(sum(closes[-55:]) / 55.0, 4)
                    if len(rows) >= 2:
                        prev10 = [float(r[2]) * scale for r in rows[-11:-1] if r[2] is not None and float(r[2]) > 0]
                        if prev10:
                            l10 = round(min(prev10), 4)

                    since_dt = str(h.get("opened_date") or h.get("since_date") or "").strip()
                    since_highs = [
                        float(r[1]) * scale for r in rows
                        if (not since_dt or str(r[0]) >= since_dt) and r[1] is not None and float(r[1]) > 0
                    ]
                    if not since_highs:
                        since_highs = [float(r[1]) * scale for r in rows[-20:] if r[1] is not None and float(r[1]) > 0]
                    if since_highs:
                        max_high = max(since_highs)

                # 尝试从本地分钟库补齐 60m / 15m MA55（若图表未预抓）
                for period_tag, attr_val in (("60m", ma55_60m), ("15m", ma55_15m)):
                    if attr_val is not None:
                        continue
                    for tbl in ("minute_bars", "etf_minute_bars"):
                        try:
                            mrows = conn.execute(
                                f"SELECT close FROM {tbl} WHERE symbol=? AND period=? ORDER BY bar_time DESC LIMIT 55",
                                (db_sym, period_tag),
                            ).fetchall()
                            if len(mrows) >= 55:
                                mvals = [float(x[0]) for x in mrows if x[0] is not None and float(x[0]) > 0]
                                if len(mvals) == 55:
                                    m_last = mvals[0]
                                    if scale != 1.0 and db_last_c > 0 and abs(m_last / db_last_c - 1.0) <= 0.15:
                                        m_scale = scale
                                    elif price > 0 and m_last > 0 and abs(price / m_last - 1.0) > 0.22:
                                        m_scale = price / m_last
                                    else:
                                        m_scale = 1.0
                                    m_avg = round((sum(mvals) / 55.0) * m_scale, 4)
                                    if period_tag == "60m":
                                        ma55_60m = m_avg
                                    else:
                                        ma55_15m = m_avg
                                    break
                        except Exception:
                            continue

            if price > 0:
                max_high = max(max_high, price) if max_high is not None else price

            cost = float(h.get("cost") or 0.0)
            cost_stop_8 = round(cost * 0.92, 4) if cost > 0 else None
            peak_pnl_pct = round((max_high / cost - 1.0) * 100.0, 2) if (cost > 0 and max_high and max_high > 0) else None
            pullback_pct = round((1.0 - price / max_high) * 100.0, 2) if (price > 0 and max_high and max_high > 0) else None

            alerts: list[str] = []
            if cost > 0 and price > 0:
                if price <= cost * 0.92:
                    alerts.append("🔴低于摊薄成本-8%参考")
                elif price <= cost * 0.95:
                    alerts.append("🟠接近摊薄成本-8%参考")
            if peak_pnl_pct is not None and pullback_pct is not None and peak_pnl_pct >= 15.0 and pullback_pct >= 8.0:
                alerts.append(f"🟠浮盈回吐{pullback_pct:.1f}%")
            if ma55_day and price > 0 and price < ma55_day:
                alerts.append("🔴破日MA55")
            if l10 and price > 0 and price < l10:
                alerts.append("🔴破10日低")
            if ma55_60m and price > 0 and price < ma55_60m:
                alerts.append("🟡破60mMA55")
            if ma55_15m and price > 0 and price < ma55_15m:
                alerts.append("⚪破15mMA55")

            h["price"] = round(price, 4) if price > 0 else 0.0
            h["pct"] = pct
            h["cost_stop_8"] = cost_stop_8
            h["ma55_15m"] = ma55_15m
            h["ma55_60m"] = ma55_60m
            h["ma55_day"] = ma55_day
            h["l10"] = l10
            h["max_high"] = round(max_high, 4) if max_high else None
            h["peak_pnl_pct"] = peak_pnl_pct
            h["pullback_pct"] = pullback_pct
            h["risk_alerts"] = alerts
    finally:
        if conn is not None:
            conn.close()
    return holdings


def build_and_save_dashboard(
    *,
    repo_dir: str,
    db_path: str,
    source_status: list[dict[str, Any]],
    prefetched_charts: dict[str, Any] | None = None,
    output_html: str | None = None,
    days: int = 20,
    max_rows: int = 25,
    serve_mode: bool = False,
) -> str:
    from aaa_core.radar_hub import build_calendar_matrix, build_fermenting_clusters

    cal = build_calendar_matrix(db_path, days=days, max_rows=max_rows)
    clusters = build_fermenting_clusters(db_path, hours=24, limit=30)
    review_ctx = collect_local_review_context(repo_dir)
    charts_map = prefetched_charts or {}
    enrich_holdings_risk_metrics(review_ctx.get("holdings") or [], db_path=db_path, charts_map=charts_map)
    html_text = render_dashboard_html(
        calendar_data=cal,
        fermenting_clusters=clusters,
        review_ctx=review_ctx,
        source_status=source_status,
        prefetched_charts=prefetched_charts,
        serve_mode=serve_mode,
    )
    out_path = output_html or os.path.join(repo_dir, "review_dashboard.html")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html_text)
    return out_path
