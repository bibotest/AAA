#!/usr/bin/env python3
"""
V4.0 热点轮动日历 & 全周期量价网页复盘台一键入口。

常用命令：
  1) 验证所有数据源连通性（东财 + 财联社 + 海外 RSS + 代理）：
       python tools/sync_radar_and_web.py --test-sources
  2) 首次运行：一次性回补东财近 20 日概念板块 + 拉取新闻 + 预载持仓分时/K线 + 打开网页：
       python tools/sync_radar_and_web.py --backfill-days 20 --open
  3) 本地实时服务模式（推荐：支持输入任意股票代码，实时切换 15秒/60秒/300秒/1分/5分/15分/30分/60分/日K/周K/月K）：
       python tools/sync_radar_and_web.py --serve --port 8765 --open
"""
from __future__ import annotations

import argparse
import http.server
import json
import os
import socketserver
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_DIR not in sys.path:
    sys.path.insert(0, REPO_DIR)

from aaa_core.intraday_chart_data import fetch_kline_orderflow, prefetch_static_charts  # noqa: E402
from aaa_core.radar_hub import (  # noqa: E402
    backfill_sector_calendar,
    fetch_all_news_sources,
    fetch_em_concept_boards,
    get_calendar_health,
    init_radar_tables,
    load_radar_config,
    save_sector_ranks,
    update_sector_holdings_map,
)
from aaa_core.web_dashboard_builder import build_and_save_dashboard, collect_local_review_context  # noqa: E402

BJ_TZ = timezone(timedelta(hours=8))


def _resolve_db_path(cli_db: str | None) -> str:
    if cli_db:
        return cli_db
    try:
        import config  # type: ignore
        p = getattr(config, "DB_PATH", "")
        if p:
            return p
    except Exception:
        pass
    return os.path.join(REPO_DIR, "ashare_20y.db")


def _extract_target_symbols(review_ctx: dict[str, Any]) -> tuple[dict[str, str], list[str], list[tuple[str, str]]]:
    sym_map: dict[str, str] = {}
    names: list[str] = []
    holding_pairs: list[tuple[str, str]] = []
    for h in review_ctx.get("holdings") or []:
        d = "".join(ch for ch in str(h.get("symbol") or "") if ch.isdigit())
        n = str(h.get("name") or "").strip()
        if len(d) == 6:
            holding_pairs.append((d, n or d))
    for group in (review_ctx.get("holdings") or [], review_ctx.get("watchlist") or [], review_ctx.get("chi_pool") or []):
        for item in group:
            raw_sym = str(item.get("symbol") or "").strip()
            digits = "".join(ch for ch in raw_sym if ch.isdigit())
            name = str(item.get("name") or "").strip()
            if len(digits) == 6 and name:
                sym_map[digits] = name
            if name and name not in names:
                names.append(name)
    return sym_map, names, holding_pairs


def run_sync(
    *,
    db_path: str,
    config_path: str,
    backfill_days: int = 0,
    output_html: str | None = None,
    serve_mode: bool = False,
    skip_holdings_map: bool = False,
    prefetch_charts: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
    cfg = load_radar_config(config_path)
    init_radar_tables(db_path)
    review_ctx = collect_local_review_context(REPO_DIR)
    sym_map, holding_names, holding_pairs = _extract_target_symbols(review_ctx)
    em_cfg = cfg.get("eastmoney_sector") or {}
    source_status: list[dict[str, Any]] = []

    # 1) 东方财富概念板块（自动检测历史是否缺失，不足 15 个交易日时自动补齐近 20 日）
    if em_cfg.get("enabled", True):
        t0 = time.time()
        try:
            health = get_calendar_health(db_path)
            target_days = int(em_cfg.get("backfill_days", 20))
            need_backfill = backfill_days > 0 or health["distinct_dates"] < min(15, target_days)
            if need_backfill:
                days_to_fill = max(backfill_days, target_days)
                reason = "手动指定" if backfill_days > 0 else f"本地仅 {health['distinct_dates']} 天，自动补全"
                print(f"[1/4] 回补概念/主线板块近 {days_to_fill} 个交易日历史（{reason}）...", flush=True)
                res = backfill_sector_calendar(db_path, cfg, days=days_to_fill)
                ok = bool(res.get("ok"))
                note = str(res.get("source_note") or "")
                src_label = f"板块轮动日历({note})" if note else "东方财富概念板块(20日回补)"
                source_status.append({
                    "name": src_label,
                    "type": "sector",
                    "ok": ok,
                    "count": int(res.get("boards_fetched", 0)),
                    "ms": int((time.time() - t0) * 1000),
                    "error": "" if ok else str(res.get("error", "")),
                })
                print(f"  [OK] 回补完成：{res.get('dates', 0)} 个交易日，最新日 {res.get('latest_date')}，板块 {res.get('boards_fetched')} 个", flush=True)
            else:
                print("[1/4] 同步概念/主线板块当日综合排名...", flush=True)
                boards = fetch_em_concept_boards(pz=300, noise_keywords=em_cfg.get("extra_noise_keywords") or [], timeout=3)
                if boards:
                    today_str = datetime.now(BJ_TZ).strftime("%Y-%m-%d")
                    cnt = save_sector_ranks(db_path, today_str, boards)
                    source_status.append({
                        "name": "东方财富概念板块",
                        "type": "sector",
                        "ok": cnt > 0,
                        "count": cnt,
                        "ms": int((time.time() - t0) * 1000),
                        "error": "" if cnt > 0 else "返回为空",
                    })
                    print(f"  [OK] 已写入 {today_str} 概念板块 {cnt} 个", flush=True)
                else:
                    res = backfill_sector_calendar(db_path, cfg, days=target_days)
                    ok = bool(res.get("ok"))
                    note = str(res.get("source_note") or "本地日线库")
                    source_status.append({
                        "name": f"板块轮动日历({note})",
                        "type": "sector",
                        "ok": ok,
                        "count": int(res.get("boards_fetched", 0)),
                        "ms": int((time.time() - t0) * 1000),
                        "error": "" if ok else str(res.get("error", "")),
                    })
                    print(f"  [OK] 已从{note}同步 {res.get('dates', 0)} 个交易日，最新日 {res.get('latest_date')}", flush=True)

            if not skip_holdings_map and sym_map:
                mapped = update_sector_holdings_map(db_path, sym_map, top_boards=35)
                print(f"  [OK] 持仓/池哥哥池板块映射命中 {mapped} 个热点板块", flush=True)
        except Exception as exc:
            source_status.append({
                "name": "东方财富概念板块",
                "type": "sector",
                "ok": False,
                "count": 0,
                "ms": int((time.time() - t0) * 1000),
                "error": str(exc)[:120],
            })
            print(f"  [WARN] 东方财富板块同步异常：{exc}", flush=True)

    # 2) 多源新闻采集
    print(f"[2/4] 拉取多源情报（代理：{cfg.get('proxy') or '系统默认'}）...", flush=True)
    news_res = fetch_all_news_sources(db_path, cfg, holdings_names=holding_names)
    source_status.extend(news_res.get("source_status") or [])
    print(f"  [OK] 共抓取 {news_res['fetched_total']} 条，新增入库 {news_res['inserted_new']} 条", flush=True)

    # 3) 预载持仓分时 & 常用 K 线（确保静态 HTML 双击也能看图）
    charts_data: dict[str, Any] = {}
    if prefetch_charts:
        targets = holding_pairs or [
            ("300508", "维宏股份"),
            ("300461", "田中精机"),
            ("588170", "科创半导ETF"),
            ("159952", "创业板ETF"),
        ]
        print(f"[3/4] 预载 {len(targets)} 只核心标的的分时/K线与红买绿卖数据...", flush=True)
        charts_data = prefetch_static_charts(targets, periods=("60s", "15m", "60m", "day"))
        print(f"  [OK] 已预载 {len(charts_data)} 只标的图表数据", flush=True)

    # 3.5) 增量更新双轨前瞻（F8-A 模拟账户 & D 强趋势观察池）
    try:
        from forward_f8a_engine import step_dual_track_forward
        step_dual_track_forward(db_path, REPO_DIR, quiet=False)
    except Exception as exc:
        print(f"  [WARN] 双轨前瞻更新跳过：{exc}", flush=True)

    # 4) 生成网页复盘台
    print("[4/4] 生成本地网页复盘台 review_dashboard.html ...", flush=True)
    out_path = build_and_save_dashboard(
        repo_dir=REPO_DIR,
        db_path=db_path,
        source_status=source_status,
        prefetched_charts=charts_data,
        output_html=output_html,
        days=int(em_cfg.get("backfill_days", 20)),
        max_rows=int(em_cfg.get("display_rows", 25)),
        serve_mode=serve_mode,
    )
    print(f"[DONE] 网页复盘台已生成：{out_path}", flush=True)
    return out_path, source_status


def run_test_sources(db_path: str, config_path: str) -> int:
    cfg = load_radar_config(config_path)
    print(f"=== AAA V4.0 数据源连通性体检（代理: {cfg.get('proxy') or '无'}）===", flush=True)
    t0 = time.time()
    em_ok = False
    try:
        boards = fetch_em_concept_boards(pz=100, noise_keywords=(cfg.get("eastmoney_sector") or {}).get("extra_noise_keywords") or [])
        em_ok = len(boards) > 0
        top3 = " / ".join(f"{b['board_name']}({b['pct']:+.2f}%)" for b in boards[:3])
        print(f"  [OK]   东方财富概念板块    {len(boards):3d} 条 | {int((time.time()-t0)*1000):4d}ms | Top3: {top3}", flush=True)
    except Exception as exc:
        print(f"  [FAIL] 东方财富概念板块    错误: {exc}", flush=True)

    t1 = time.time()
    k_res = fetch_kline_orderflow("300508", "60s")
    if k_res.get("ok"):
        print(f"  [OK]   300508 分时量价     {len(k_res['bars']):3d} 根 | {int((time.time()-t1)*1000):4d}ms | {k_res['mode_label']}", flush=True)
    else:
        print(f"  [FAIL] 300508 分时量价     错误: {k_res.get('error')}", flush=True)

    news_res = fetch_all_news_sources(db_path, cfg)
    ok_cnt, fail_cnt = (1 if em_ok else 0), (0 if em_ok else 1)
    for st in news_res.get("source_status") or []:
        if st["ok"] is True:
            ok_cnt += 1
            print(f"  [OK]   {st['name']:<24} {st['count']:3d} 条 | {st['ms']:4d}ms", flush=True)
        elif st["ok"] is None:
            print(f"  [WAIT] {st['name']:<24} {st['error']}", flush=True)
        else:
            fail_cnt += 1
            print(f"  [FAIL] {st['name']:<24} {st['ms']:4d}ms | {st['error']}", flush=True)

    print(f"\n体检汇总：正常 {ok_cnt} 个，失败 {fail_cnt} 个。", flush=True)
    if fail_cnt > 0:
        print("提示：若海外 RSS 失败，请检查 radar_sources.json 中的 proxy 端口是否与你本地代理一致（如 7890 / 7897 / 10809）。", flush=True)
    return 0 if ok_cnt > 0 else 1


def _is_a_share_trading_time(now_bj: datetime | None = None) -> bool:
    now = now_bj or datetime.now(BJ_TZ)
    if now.weekday() >= 5:
        return False
    hm = now.hour * 60 + now.minute
    return (9 * 60 + 20) <= hm <= (15 * 60 + 15)


class _ThreadingServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve_dashboard(db_path: str, config_path: str, port: int, open_browser: bool) -> None:
    sync_lock = threading.Lock()
    default_html = os.path.join(REPO_DIR, "review_dashboard.html")
    state: dict[str, Any] = {
        "out_path": default_html if os.path.exists(default_html) else "",
        "last_sync_ts": 0.0,
        "syncing": False,
    }

    def _do_sync(skip_map: bool = False) -> str:
        with sync_lock:
            state["syncing"] = True
            try:
                out_p, _ = run_sync(
                    db_path=db_path,
                    config_path=config_path,
                    serve_mode=True,
                    skip_holdings_map=skip_map,
                    prefetch_charts=True,
                )
                state["out_path"] = out_p
                state["last_sync_ts"] = time.time()
                return out_p
            finally:
                state["syncing"] = False

    def _trigger_bg_sync(skip_map: bool = True) -> None:
        if state["syncing"]:
            return

        def _worker() -> None:
            if not sync_lock.acquire(blocking=False):
                return
            state["syncing"] = True
            try:
                out_p, _ = run_sync(
                    db_path=db_path,
                    config_path=config_path,
                    serve_mode=True,
                    skip_holdings_map=skip_map,
                    prefetch_charts=True,
                )
                state["out_path"] = out_p
                state["last_sync_ts"] = time.time()
            except Exception as exc:
                print(f"[后台刷新异常] {exc}", flush=True)
            finally:
                state["syncing"] = False
                sync_lock.release()

        threading.Thread(target=_worker, daemon=True).start()

    def _bg_refresher() -> None:
        while True:
            interval = 180 if _is_a_share_trading_time() else 1800
            time.sleep(30)
            if time.time() - state["last_sync_ts"] >= interval:
                _trigger_bg_sync(skip_map=True)

    loading_html = (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta http-equiv='refresh' content='3'><title>AAA 复盘台初始化中</title>"
        "<style>body{background:#0b1020;color:#e2e8f0;font-family:system-ui,sans-serif;"
        "display:flex;align-items:center;justify-content:center;height:100vh;margin:0}"
        ".box{text-align:center;padding:28px 36px;border:1px solid #24324f;border-radius:12px;background:#111933}"
        "</style></head><body><div class='box'><h3>正在后台同步最新行情与热点日历...</h3>"
        "<p style='color:#94a3b8'>页面将在 3 秒后自动刷新，无需手动等待</p></div></body></html>"
    ).encode("utf-8")

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _safe_write(self, body: bytes) -> None:
            try:
                self.wfile.write(body)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass

        def _send_json(self, obj: Any, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self._safe_write(body)

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            if parsed.path in ("/", "/index.html", "/review_dashboard.html"):
                # 立即返回页面，绝不阻塞浏览器；若数据过期则在后台静默刷新
                age = time.time() - state["last_sync_ts"]
                if state["last_sync_ts"] == 0.0 or age >= 180:
                    _trigger_bg_sync(skip_map=True)
                out_path = state["out_path"]
                if out_path and os.path.exists(out_path):
                    with open(out_path, "rb") as f:
                        body = f.read()
                else:
                    body = loading_html
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self._safe_write(body)
            elif parsed.path == "/api/kline":
                qs = urllib.parse.parse_qs(parsed.query)
                code = (qs.get("code") or ["300508"])[0]
                period = (qs.get("period") or ["60s"])[0]
                res = fetch_kline_orderflow(code, period)
                self._send_json(res)
            else:
                self.send_error(404)

        def do_POST(self) -> None:
            if self.path == "/api/refresh":
                _do_sync(skip_map=True)
                self._send_json({"ok": True})
            else:
                self.send_error(404)

    host = "127.0.0.1"
    url = urllib.parse.urlunsplit(("http", f"{host}:{port}", "/", "", ""))
    with _ThreadingServer((host, port), Handler) as httpd:
        print(f"本地复盘台已启动：{url} （秒开不阻塞，后台自动保鲜，按 Ctrl+C 退出）", flush=True)
        _trigger_bg_sync(skip_map=False)
        threading.Thread(target=_bg_refresher, daemon=True).start()
        if open_browser:
            threading.Timer(0.4, lambda: webbrowser.open(url)).start()
        httpd.serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(description="AAA V4.0 热点轮动日历与全周期量价网页复盘台")
    parser.add_argument("--db", default=None, help="SQLite 数据库路径（默认自动读取 config.DB_PATH 或 ashare_20y.db）")
    parser.add_argument("--config", default=os.path.join(REPO_DIR, "radar_sources.json"), help="数据源配置文件路径")
    parser.add_argument("--test-sources", action="store_true", help="仅测试各数据源与代理连通性")
    parser.add_argument("--backfill-days", type=int, default=0, help="回补东方财富近 N 个交易日概念板块历史（首次建议 20）")
    parser.add_argument("--output", default=None, help="输出 HTML 路径（默认 review_dashboard.html）")
    parser.add_argument("--open", action="store_true", help="生成后自动在默认浏览器打开")
    parser.add_argument("--serve", action="store_true", help="启动本地实时复盘网页服务（支持任意代码与全周期 K 线实时拉取）")
    parser.add_argument("--port", type=int, default=8765, help="本地服务端口（默认 8765）")
    args = parser.parse_args()

    db_path = _resolve_db_path(args.db)
    if args.test_sources:
        return run_test_sources(db_path, args.config)
    if args.serve:
        serve_dashboard(db_path, args.config, args.port, args.open)
        return 0

    out_path, _ = run_sync(
        db_path=db_path,
        config_path=args.config,
        backfill_days=args.backfill_days,
        output_html=args.output,
        serve_mode=False,
    )
    if args.open:
        webbrowser.open(Path(out_path).resolve().as_uri())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
