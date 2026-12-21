#!/usr/bin/env python3
"""V3.5.2 完整实战升级脚本（移除 Windows 定时任务，绝不触碰本地 config.py）"""
from __future__ import annotations

import py_compile
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent


def patch_file(rel: str, replacements: list[tuple[str, str]], label: str) -> None:
    p = BASE / rel
    text = p.read_text(encoding="utf-8")
    changed = 0
    for old, new in replacements:
        if new in text:
            continue
        if old not in text:
            print(f"  [WARN] {rel} 未找到片段: {old[:55]!r}")
            continue
        text = text.replace(old, new, 1)
        changed += 1
    p.write_text(text, encoding="utf-8", newline="\n")
    py_compile.compile(str(p), doraise=True)
    print(f"  [OK] {rel} ({label}, {changed}处更新)")


def main() -> None:
    print("=== 1. 移除 Windows 本地定时任务及批处理启动器 ===")
    subprocess.run([sys.executable, str(BASE / "setup_windows_tasks.py"), "--remove"], cwd=str(BASE), check=False)
    for bat in ("_run_intraday.bat", "_run_daily_close.bat"):
        bp = BASE / bat
        if bp.exists():
            bp.unlink()
            print(f"  [OK] 已删除 {bat}")

    print("\n=== 2. 应用 V3.5.2 实战升级补丁（保留本地 config.py）===")

    patch_file(
        "market_radars.py",
        [
            (
                '    triggered = (pool_mult >= 1.8 and total_amt >= 60.0) or any(m >= 2.3 and a >= 15.0 for m, _, a, _ in surges)\n'
                '    summary = f"核心宽基成交 {total_amt:.1f}亿（同时点 **{pool_mult:.2f}x** 20日均额）"\n'
                '    if surges:\n'
                '        top_txt = "、".join(f"{n}({m:.1f}x/{p:+.2f}%)" for m, n, _, p in surges[:3])\n'
                '        summary += f"｜放量：{top_txt}"',
                '    triggered = (pool_mult >= 1.5 and total_amt >= 50.0)\n'
                '    summary = f"大资金进场托底：几大宽基合计成交 {total_amt:.1f}亿（相当于平时同时点的 **{pool_mult:.2f}倍**）"\n'
                '    if surges:\n'
                '        top_txt = "、".join(f"{n}({m:.1f}倍/{p:+.2f}%)" for m, n, _, p in surges[:3])\n'
                '        summary += f"｜领衔放量：{top_txt}"',
            ),
        ],
        "宽基整体>=1.5x+大白话",
    )

    patch_file(
        "sentiment_pool.py",
        [
            (
                '    summary_line = (\n'
                '        f"涨停 {zt_count} / 炸板 {zb_count} / 跌停 {dt_count}｜"\n'
                '        f"封板率 {seal_rate:.1f}%（{relay_status}）｜最高 {max_lbc} 板｜主攻：{hot_txt}"\n'
                '    )',
                '    summary_line = (\n'
                '        f"涨停 {zt_count} / 炸板 {zb_count} / 跌停 {dt_count}｜"\n'
                '        f"最高 {max_lbc} 板｜主攻：{hot_txt}"\n'
                '    )',
            ),
        ],
        "移除展示封板率",
    )

    patch_file(
        "intraday_minute_monitor.py",
        [
            (
                '        "last_alert": {},',
                '        "last_alert": {},\n        "last_alert_price": {},\n        "open_pos_t": {},\n        "allocated_cash_pct": 0.0,',
            ),
            (
                'def mark_alert_sent(daily_state: dict, key: str) -> None:\n'
                '    daily_state["last_alert"][key] = time.time()\n'
                '    save_daily_state(daily_state)',
                'def mark_alert_sent(daily_state: dict, key: str) -> None:\n'
                '    daily_state["last_alert"][key] = time.time()\n'
                '    save_daily_state(daily_state)\n\n\n'
                'def price_moved_enough(daily_state: dict, key: str, price: float, min_move_pct: float = 1.5) -> bool:\n'
                '    pmap = daily_state.setdefault("last_alert_price", {})\n'
                '    prev = pmap.get(key)\n'
                '    if prev is None or prev <= 0:\n'
                '        return True\n'
                '    return abs(price / float(prev) - 1.0) * 100.0 >= min_move_pct\n\n\n'
                'def mark_alert_price(daily_state: dict, key: str, price: float) -> None:\n'
                '    daily_state.setdefault("last_alert_price", {})[key] = round(float(price), 4)\n'
                '    save_daily_state(daily_state)',
            ),
            (
                "    if push_wechat(f\"【{labels[event]}】{h['name']} {q['pct']:+.2f}%\", f\"{tick:%H:%M} 现价 {q['price']:.3f}｜{full_note}\"):\n"
                "        mark_alert_sent(state, key)\n"
                "        log_signal('STRUCTURE_' + event, code, h['name'], q['price'], q['vwap'], q['pct'], full_note)",
                "    if push_wechat(f\"【{labels[event]}】{h['name']} {q['pct']:+.2f}%\", f\"{tick:%H:%M} 现价 {q['price']:.3f}｜{full_note}\"):\n"
                "        mark_alert_sent(state, key)\n"
                "        if event == 'OPEN_DIP':\n"
                "            state.setdefault('open_pos_t', {})[code] = {\n"
                "                'price': float(q['price']), 'peak': float(q['price']),\n"
                "                'seen_above_vwap': False, 'sent_exit': False,\n"
                "            }\n"
                "            state['allocated_cash_pct'] = float(state.get('allocated_cash_pct', 0.0)) + 5.0\n"
                "            save_daily_state(state)\n"
                "        log_signal('STRUCTURE_' + event, code, h['name'], q['price'], q['vwap'], q['pct'], full_note)",
            ),
            (
                "        mood = f'封板率 {seal:.1f}%' if data.get('relay_status') in ('FRIENDLY', 'UNFRIENDLY') and isinstance(seal, (int, float)) else '情绪未知'\n"
                "        sections.append(f\"上次扫描 {data.get('scanned_count', '未知')} 只｜{mood}｜恐慌雷达{'触发' if data.get('panic_active') else '未触发'}\")",
                "        pre_notes = []\n"
                "        sc_cnt = data.get('scanned_count')\n"
                "        if isinstance(sc_cnt, int) and sc_cnt < 4500:\n"
                "            pre_notes.append(f'⚠️ 扫描覆盖偏低({sc_cnt}只)')\n"
                "        if data.get('panic_active'):\n"
                "            pre_notes.append('🚨 恐慌雷达触发')\n"
                "        if pre_notes:\n"
                "            sections.append('｜'.join(pre_notes))",
            ),
            (
                '                f"【国家队ETF放量雷达】同时点 {nt_radar[\'pool_mult\']:.2f}x",\n'
                '                f"{nt_radar[\'summary\']}\\n说明：核心宽基放量代表大资金托底活跃，可作为左侧安全垫参考，右侧仍以 60m/15m MA55 企稳为准。{sent_note}",',
                '                f"【大资金托底雷达】宽基放量 {nt_radar[\'pool_mult\']:.2f}倍",\n'
                '                f"{nt_radar[\'summary\']}\\n大白话：几只核心宽基ETF加起来比平时同一时间多成交了超过一半，说明大资金在真金白银托底，可作安全垫参考。{sent_note}",',
            ),
            (
                '        if 1440 <= hm <= 1444 and (not daily_state.get("preclose_sent")):',
                '        if 1438 <= hm <= 1452 and (not daily_state.get("preclose_sent")):',
            ),
            (
                '                "\\n### 14:40 尾盘隔夜风控评估",\n'
                '                "\\n".join(h_lines),\n'
                '            ])',
                '                "\\n### 14:40 尾盘隔夜风控评估（附观察池尾盘确认）",\n'
                '                "\\n".join(h_lines),\n'
                '                "\\n".join(\n'
                '                    f"- **观察池尾盘确认 · {w[\'name\']}**：现价 {quotes[w[\'tx_code\']][\'price\']:.2f}（{quotes[w[\'tx_code\']][\'pct\']:+.2f}%）｜日内低点 {quotes[w[\'tx_code\']][\'low\']:.2f}（{\'守住防守线\' if quotes[w[\'tx_code\']][\'price\'] >= quotes[w[\'tx_code\']][\'low\'] * 1.003 else \'逼近日低慎买\'}）"\n'
                '                    for w in watchlist if w["tx_code"] in quotes and daily_state["watch_state"].get(w["tx_code"]) == "ALLOW_BUY"\n'
                '                ),\n'
                '            ])',
            ),
            (
                '            if q["vwap_dev"] >= h["rev_t_vwap"] and q["pct"] >= 2.0:\n'
                '                sell_pct = max(3.0, round(pw / (2.0 if not allow_pos_t else 3.0)))\n'
                '                def_hint = (\n'
                '                    f"当前处于 `{t_state}`，借冲高果断反T/减仓 **{sell_pct:.0f}%**（约现有 {pw:.0f}% 仓的一半），不急着接回。"\n'
                '                    if not allow_pos_t\n'
                '                    else f"建议先高抛 **{sell_pct:.0f}%**（约现有 {pw:.0f}% 仓的 1/3），回踩均价 {q[\'vwap\']:.3f} 再考虑接回。"\n'
                '                )\n'
                '                if push_with_cooldown(\n'
                '                    daily_state, f"hold_{code}_rev_t",\n'
                '                    f"【反T高抛·卖{sell_pct:.0f}%】{name} {q[\'pct\']:+.2f}%",\n'
                '                    f"现价 **{q[\'price\']:.3f}**，高于均价 {q[\'vwap\']:.3f} 达 **{q[\'vwap_dev\']:+.2f}%**。\\n"\n'
                '                    f"**仓位建议**：{def_hint}{sent_note}",\n'
                '                ):\n'
                '                    log_signal("REV_T_SELL", code, name, q["price"], q["vwap"], q["pct"], f"VWAP{q[\'vwap_dev\']:+.2f}%|卖{sell_pct:.0f}%")',
                '            is_etf_h = code.startswith(("sh5", "sz1"))\n'
                '            m60_ma55 = float(st.get("ma55_60m") or 0.0)\n'
                '            d_ma55 = float(st.get("ma55_d") or 0.0)\n'
                '            h_base = trend_baselines.get(code, {})\n'
                '            hi10 = float(h_base.get("hi10") or 0.0)\n'
                '            d5_h = float(delta5_map.get(code, 0.0))\n'
                '            t_rec = daily_state.setdefault("open_pos_t", {}).get(code)\n'
                '            if t_rec and not t_rec.get("sent_exit") and float(t_rec.get("price", 0.0)) > 0:\n'
                '                entry_p = float(t_rec["price"])\n'
                '                peak_p = max(float(t_rec.get("peak", entry_p)), float(q["price"]))\n'
                '                if peak_p > float(t_rec.get("peak", 0.0)):\n'
                '                    t_rec["peak"] = peak_p\n'
                '                if q["price"] >= q["vwap"]:\n'
                '                    t_rec["seen_above_vwap"] = True\n'
                '                gain_t = (q["price"] / entry_p - 1.0) * 100.0\n'
                '                pullback_from_peak = (1.0 - q["price"] / peak_p) * 100.0 if peak_p > 0 else 0.0\n'
                '                mkt_strong = (int(sentiment.get("zt_count", 0)) >= 60 and int(sentiment.get("dt_count", 0)) <= 5) or (float(nt_radar.get("pool_mult", 0.0)) >= 1.3)\n'
                '                pb_limit = (0.70 if is_etf_h else 1.20) if mkt_strong else (0.45 if is_etf_h else 0.70)\n'
                '                res_levels = [(v, lbl) for v, lbl in ((m60_ma55, "60m MA55"), (d_ma55, "日MA55"), (hi10, "10日高点")) if v > entry_p]\n'
                '                near_res = next((lbl for v, lbl in res_levels if peak_p >= v * 0.994), "")\n'
                '                exit_reason = ""\n'
                '                if gain_t > 0.3:\n'
                '                    if near_res and (d5_h <= -0.25 or pullback_from_peak >= (0.35 if is_etf_h else 0.55)):\n'
                '                        exit_reason = f"冲高触及{near_res}压力后动能转弱（自高点{peak_p:.3f}回落{pullback_from_peak:.2f}%，5m{d5_h:+.2f}%）"\n'
                '                    elif t_rec.get("seen_above_vwap") and (q["price"] < q["vwap"]) and (d5_h <= -0.20):\n'
                '                        exit_reason = f"冲高后跌破分时均价({q[\'vwap\']:.3f})，分时承接转弱"\n'
                '                    elif (pullback_from_peak >= pb_limit) and (d5_h <= -0.35):\n'
                '                        mkt_lbl = "今日盘面偏强，已放宽回撤容忍度" if mkt_strong else "今日盘面偏弱，收紧回撤保护"\n'
                '                        exit_reason = f"自高点{peak_p:.3f}回落{pullback_from_peak:.2f}%且5m转负({d5_h:+.2f}%)（{mkt_lbl}）"\n'
                '                    elif hm >= 1445:\n'
                '                        exit_reason = f"尾盘全程强势未现滞涨（当前浮盈{gain_t:+.2f}%），可择机兑现正T或留作底仓"\n'
                '                if exit_reason:\n'
                '                    title_t = f"【正T尾盘决策】{name} {q[\'pct\']:+.2f}%" if hm >= 1445 else f"【正T滞涨兑现】{name} {q[\'pct\']:+.2f}%"\n'
                '                    if push_wechat(\n'
                '                        title_t,\n'
                '                        f"日内低吸参考 {entry_p:.3f} -> 最高 {peak_p:.3f} -> 现价 **{q[\'price\']:.3f}**（该笔正T浮盈 **{gain_t:+.2f}%**）。\\n"\n'
                '                        f"**触发依据**：{exit_reason}。{sent_note}",\n'
                '                    ):\n'
                '                        t_rec["sent_exit"] = True\n'
                '                        save_daily_state(daily_state)\n'
                '                        log_signal("POS_T_EXIT", code, name, q["price"], q["vwap"], q["pct"], f"入{entry_p:.3f}|高{peak_p:.3f}|盈{gain_t:+.2f}%")\n'
                '\n'
                '            hit_vwap_rev = (q["vwap_dev"] >= h["rev_t_vwap"]) and (q["pct"] >= (1.2 if is_etf_h else 2.0))\n'
                '            hit_m60_resist = (not allow_pos_t) and (m60_ma55 > 0) and (q["price"] >= m60_ma55 * 0.995) and (q["pct"] >= (0.8 if is_etf_h else 1.5))\n'
                '            if hit_vwap_rev or hit_m60_resist:\n'
                '                sell_pct = max(3.0, round(pw / (2.0 if not allow_pos_t else 3.0)))\n'
                '                reason_txt = (\n'
                '                    f"反抽触及60m MA55强压力({m60_ma55:.3f})"\n'
                '                    if hit_m60_resist and not hit_vwap_rev\n'
                '                    else f"高于分时均价 {q[\'vwap\']:.3f} 达 {q[\'vwap_dev\']:+.2f}%"\n'
                '                )\n'
                '                def_hint = (\n'
                '                    f"当前处于 `{t_state}`，借反抽果断反T/减仓 **{sell_pct:.0f}%**（约现有 {pw:.0f}% 仓的一半），不急着接回。"\n'
                '                    if not allow_pos_t\n'
                '                    else f"建议先高抛 **{sell_pct:.0f}%**（约现有 {pw:.0f}% 仓的 1/3），回踩均价 {q[\'vwap\']:.3f} 再考虑接回。"\n'
                '                )\n'
                '                rev_key = f"hold_{code}_rev_t"\n'
                '                if price_moved_enough(daily_state, rev_key, q["price"], 1.2) and push_with_cooldown(\n'
                '                    daily_state, rev_key,\n'
                '                    f"【持仓反抽·反T卖{sell_pct:.0f}%】{name} {q[\'pct\']:+.2f}%",\n'
                '                    f"现价 **{q[\'price\']:.3f}**（{reason_txt}）。\\n"\n'
                '                    f"**仓位建议**：{def_hint}\\n"\n'
                '                    f"**V3.5红线**：允许原仓位内做T；单票浮亏超-8%禁加仓，-12%硬止血。{sent_note}",\n'
                '                ):\n'
                '                    mark_alert_price(daily_state, rev_key, q["price"])\n'
                '                    log_signal("REV_T_SELL", code, name, q["price"], q["vwap"], q["pct"], f"{reason_txt}|卖{sell_pct:.0f}%")',
            ),
            (
                '                if push_with_cooldown(\n'
                '                    daily_state, f"hold_{code}_pos_t",\n'
                '                    f"【正T低吸·买{buy_pct:.0f}%】{name} {q[\'pct\']:+.2f}%",\n'
                '                    f"现价 **{q[\'price\']:.3f}**（当前 {pw:.0f}% 仓｜MA55：`{t_state}`），低于均价 {q[\'vwap\']:.3f} 达 **{q[\'vwap_dev\']:+.2f}%**。\\n"\n'
                '                    f"**仓位建议**：趋势多头支持正T，建议低吸 **{buy_pct:.0f}%** 总资金，反抽均价附近兑现。{sent_note}",\n'
                '                ):\n'
                '                    log_signal("POS_T_BUY", code, name, q["price"], q["vwap"], q["pct"], f"VWAP{q[\'vwap_dev\']:+.2f}%|买{buy_pct:.0f}%")',
                '                if push_with_cooldown(\n'
                '                    daily_state, f"hold_{code}_pos_t",\n'
                '                    f"【正T低吸·买{buy_pct:.0f}%】{name} {q[\'pct\']:+.2f}%",\n'
                '                    f"现价 **{q[\'price\']:.3f}**（当前 {pw:.0f}% 仓｜MA55：`{t_state}`），低于均价 {q[\'vwap\']:.3f} 达 **{q[\'vwap_dev\']:+.2f}%**。\\n"\n'
                '                    f"**仓位建议**：趋势多头支持正T，建议低吸 **{buy_pct:.0f}%** 总资金，后续按压力位+分时量价滞涨动态提示兑现。{sent_note}",\n'
                '                ):\n'
                '                    daily_state.setdefault("open_pos_t", {})[code] = {"price": float(q["price"]), "peak": float(q["price"]), "seen_above_vwap": False, "sent_exit": False}\n'
                '                    daily_state["allocated_cash_pct"] = float(daily_state.get("allocated_cash_pct", 0.0)) + float(buy_pct)\n'
                '                    save_daily_state(daily_state)\n'
                '                    log_signal("POS_T_BUY", code, name, q["price"], q["vwap"], q["pct"], f"VWAP{q[\'vwap_dev\']:+.2f}%|买{buy_pct:.0f}%")',
            ),
            (
                '                if (-1.5 <= q["pct"] <= 3.8) and (-0.5 <= q["vwap_dev"] <= 0.6) and (q["price"] > q["low"] * 1.005) and (hm >= 940):\n'
                '                    if push_with_cooldown(\n'
                '                        daily_state, f"buy_{code}_pullback",\n'
                '                        f"【{prefix}·低吸买入】{name} {q[\'pct\']:+.2f}%",\n'
                '                        f"{tier_lbl}（{tag}）｜现价 **{q[\'price\']:.2f}**，回踩均价 {q[\'vwap\']:.2f} 企稳，低点 {q[\'low\']:.2f} 防守。\\n"\n'
                '                        f"**仓位建议**：{pos_s}（当前总仓位约 {total_pos:.0f}%，硬止损设在当日低点下 1.5%）。{sent_note}",\n'
                '                        cooldown=1800,\n'
                '                    ):\n'
                '                        log_signal("OPEN_PULLBACK", code, name, q["price"], q["vwap"], q["pct"], f"{tier_lbl}|{pos_s}")\n'
                '                elif (2.0 <= q["pct"] <= 6.2) and (0.8 <= q["vwap_dev"] <= 2.8) and (d5 >= 1.2):\n'
                '                    if push_with_cooldown(\n'
                '                        daily_state, f"buy_{code}_breakout",\n'
                '                        f"【{prefix}·点火买入】{name} {q[\'pct\']:+.2f}%",\n'
                '                        f"{tier_lbl}（{tag}）｜5分钟急拉 **{d5:+.2f}%**，站稳均价 {q[\'vwap\']:.2f}，防守看均价。\\n"\n'
                '                        f"**仓位建议**：{pos_s}（当前总仓位约 {total_pos:.0f}%，跌破分时均价止损）。{sent_note}",\n'
                '                        cooldown=1800,\n'
                '                    ):\n'
                '                        log_signal("OPEN_BREAKOUT", code, name, q["price"], q["vwap"], q["pct"], f"{tier_lbl}|{pos_s}")',
                '                pb_key = f"buy_{code}_pullback"\n'
                '                bk_key = f"buy_{code}_breakout"\n'
                '                rem_cash = max(0.0, cash_pct - float(daily_state.get("allocated_cash_pct", 0.0)))\n'
                '                budget_note = (\n'
                '                    f"⚠️ 今日现金预算已满（余约 {rem_cash:.0f}%），仅限由弱势旧仓反抽置换，严禁透支满仓"\n'
                '                    if rem_cash < 5.0\n'
                '                    else f"{pos_s}（今日剩余可用现金预算约 {rem_cash:.0f}%｜浮亏超-8%禁加仓/-12%硬止血）"\n'
                '                )\n'
                '                if (-1.5 <= q["pct"] <= 3.8) and (-0.5 <= q["vwap_dev"] <= 0.6) and (q["price"] > q["low"] * 1.005) and (hm >= 940):\n'
                '                    if price_moved_enough(daily_state, pb_key, q["price"], 1.5) and push_with_cooldown(\n'
                '                        daily_state, pb_key,\n'
                '                        f"【{prefix}·低吸买入】{name} {q[\'pct\']:+.2f}%",\n'
                '                        f"{tier_lbl}（{tag}）｜现价 **{q[\'price\']:.2f}**，回踩均价 {q[\'vwap\']:.2f} 企稳，低点 {q[\'low\']:.2f} 防守。\\n"\n'
                '                        f"**仓位建议**：{budget_note}。{sent_note}",\n'
                '                        cooldown=1800,\n'
                '                    ):\n'
                '                        mark_alert_price(daily_state, pb_key, q["price"])\n'
                '                        daily_state["allocated_cash_pct"] = float(daily_state.get("allocated_cash_pct", 0.0)) + (5.0 if is_dragon else 10.0)\n'
                '                        save_daily_state(daily_state)\n'
                '                        log_signal("OPEN_PULLBACK", code, name, q["price"], q["vwap"], q["pct"], f"{tier_lbl}|{pos_s}")\n'
                '                elif (hm >= 940) and (2.0 <= q["pct"] <= 4.5) and (0.8 <= q["vwap_dev"] <= 2.2) and (d5 >= 1.2):\n'
                '                    if price_moved_enough(daily_state, bk_key, q["price"], 1.5) and push_with_cooldown(\n'
                '                        daily_state, bk_key,\n'
                '                        f"【{prefix}·点火买入】{name} {q[\'pct\']:+.2f}%",\n'
                '                        f"{tier_lbl}（{tag}）｜5分钟急拉 **{d5:+.2f}%**，站稳均价 {q[\'vwap\']:.2f}，防守看均价。\\n"\n'
                '                        f"**仓位建议**：{budget_note}。{sent_note}",\n'
                '                        cooldown=1800,\n'
                '                    ):\n'
                '                        mark_alert_price(daily_state, bk_key, q["price"])\n'
                '                        daily_state["allocated_cash_pct"] = float(daily_state.get("allocated_cash_pct", 0.0)) + (5.0 if is_dragon else 10.0)\n'
                '                        save_daily_state(daily_state)\n'
                '                        log_signal("OPEN_BREAKOUT", code, name, q["price"], q["vwap"], q["pct"], f"{tier_lbl}|{pos_s}")',
            ),
            ('V3.4 ({today_str})', 'V3.5.2 ({today_str})'),
            ('11:30午间复盘 V3.4', '11:30午间复盘 V3.5.2'),
            ('14:40尾盘隔夜风控评估 V3.4', '14:40尾盘隔夜风控评估 V3.5.2'),
        ],
        "动态正T量价阻力闭环+防早盘追高+现金预算+反T遇压+14:40防漏",
    )

    patch_file(
        "daily_scanner.py",
        [
            (
                '    opt_short2, opt_dragon2b, opt_short1_20cm, opt_short4_raw = [], [], [], []\n'
                '    swing_candidates, uzi_picks = [], []',
                '    opt_short2, opt_dragon2b, opt_short1_20cm, opt_short4_raw = [], [], [], []\n'
                '    swing_candidates, uzi_picks = [], []\n'
                '    apron_picks, uzi_low_picks, dragon_pullback_picks, b_rebound_picks = [], [], [], []',
            ),
            (
                '        is_20cm = sym.startswith(("30", "68"))\n'
                '        zt_th, dt_th, zt_prev = (19.3, -19.5, 18.5) if is_20cm else (9.5, -9.5, 9.3)\n'
                '        amt_yi = amt / 1e8\n'
                '        code6 = sym.split(".")[0]\n'
                '        zt_info = zt_map.get(code6)\n'
                '        ma55_dist = (close_now / ma55 - 1.0) * 100.0 if ma55 > 0 else 0.0',
                '        if sym.startswith(("8", "4", "92")):\n'
                '            continue\n'
                '        is_20cm = sym.startswith(("30", "68"))\n'
                '        zt_th, dt_th, zt_prev = (19.3, -19.5, 18.5) if is_20cm else (9.5, -9.5, 9.3)\n'
                '        amt_yi = amt / 1e8\n'
                '        code6 = sym.split(".")[0]\n'
                '        zt_info = zt_map.get(code6)\n'
                '        ma55_dist = (close_now / ma55 - 1.0) * 100.0 if ma55 > 0 else 0.0\n'
                '        ma10 = float(c.tail(10).mean())\n'
                '        dist_ma10 = (close_now / ma10 - 1.0) * 100.0 if ma10 > 0 else 0.0\n'
                '        dist_ma20 = (close_now / ma20 - 1.0) * 100.0 if ma20 > 0 else 0.0',
            ),
            (
                '        if is_donchian_break or is_low_ignite:\n'
                '            if is_uzi_confirm:\n'
                '                rec["score"] += 1.5\n'
                '            if zt_info and zt_info.get("hybk") in hot_inds:\n'
                '                rec["score"] += 1.0\n'
                '            swing_candidates.append(rec)',
                '        if (is_donchian_break or is_low_ignite) and (ma55_dist <= 12.0):\n'
                '            if is_uzi_confirm:\n'
                '                rec["score"] += 1.5\n'
                '            if zt_info and zt_info.get("hybk") in hot_inds:\n'
                '                rec["score"] += 1.0\n'
                '            swing_candidates.append(rec)\n'
                '        if (0.0 <= ma55_dist <= 8.0) and ma55_up and (2.5 <= pct <= 7.5) and (vr >= 2.0) and (close_pos >= 0.65) and (amt >= 5e8):\n'
                '            uzi_low_picks.append(rec)\n'
                '            tags.append("UZI低位倍量")\n'
                '        daily_pcts = c.pct_change() * 100.0\n'
                '        lu_2_4 = (daily_pcts.iloc[-5:-1] >= zt_th).any() if len(daily_pcts) >= 6 else False\n'
                '        if lu_2_4 and (-3.5 <= pct <= 3.5) and (vr <= 0.85) and (ma55_dist <= 12.0) and (close_now > ma10) and (amt >= 4e8):\n'
                '            apron_picks.append(rec)\n'
                '            tags.append("Sequoia停机坪")\n'
                '        lu_5_18 = (daily_pcts.iloc[-19:-4] >= zt_th).any() if len(daily_pcts) >= 20 else False\n'
                '        near_ma10_20 = (-2.0 <= dist_ma10 <= 3.0) or (-2.0 <= dist_ma20 <= 3.0)\n'
                '        if lu_5_18 and near_ma10_20 and (-4.0 <= pct <= 3.0) and (vr <= 0.85) and (ma55_dist <= 12.0) and (amt >= 4e8):\n'
                '            dragon_pullback_picks.append(rec)\n'
                '            tags.append("龙回头缩量踩线")\n'
                '        if ((pct_3d <= -8.0) or (pct_5d <= -12.0)) and (close_pos >= 0.50 or pct >= -1.5) and (amt >= 5e8) and (ma55_dist <= 5.0):\n'
                '            b_rebound_picks.append(rec)\n'
                '            tags.append("核心急跌B反")',
            ),
            (
                '    for lst in (swing_candidates, opt_dragon2b, opt_short2, uzi_picks):',
                '    for lst in (swing_candidates, opt_dragon2b, opt_short2, uzi_picks, apron_picks, uzi_low_picks, dragon_pullback_picks, b_rebound_picks):',
            ),
            (
                '    swing_added = 0\n'
                '    if swing_env_allow:\n'
                '        swing_added += add_wl(resonance3_picks, "MULTI_RESONANCE", "产业波段·共振", 2, swing_pos_hint)\n'
                '        if swing_added < 2:\n'
                '            swing_added += add_wl(swing_candidates, "SWING_TREND", "产业波段·趋势", 2 - swing_added, swing_pos_hint)\n'
                '    elif resonance3_picks:\n'
                '        swing_added += add_wl(resonance3_picks, "MULTI_RESONANCE", "产业波段·弱市强共振", 1, f"弱市严控 ≤{min(8, int(cash_pct))}%")\n'
                '\n'
                '    dragon_added = 0\n'
                '    if dragon_env_allow and len(new_wl) < MAX_DAILY_PICKS:\n'
                '        if opt_dragon2b:\n'
                '            dragon_added += add_wl(opt_dragon2b, "DRAGON_2B", "短线擒龙·二板确认", 1, dragon_pos_hint)\n'
                '        elif clean_first_boards:\n'
                '            dragon_added += add_wl(clean_first_boards, "DRAGON_1B", "短线擒龙·顺风早板", 1, dragon_pos_hint)',
                '    swing_added, dragon_added = 0, 0\n'
                '    if bull_env or growth_etf_bull:\n'
                '        swing_added += add_wl(uzi_low_picks, "UZI_LOW_VOL", "V3.5·UZI低位倍量", 1, swing_pos_hint)\n'
                '        if len(new_wl) < MAX_DAILY_PICKS:\n'
                '            dragon_added += add_wl(apron_picks, "SEQUOIA_APRON", "V3.5·Sequoia停机坪", 1, dragon_pos_hint)\n'
                '        if len(new_wl) < MAX_DAILY_PICKS:\n'
                '            swing_added += add_wl(resonance3_picks or swing_candidates, "SWING_TREND", "V3.5·低位波段趋势", MAX_DAILY_PICKS - len(new_wl), swing_pos_hint)\n'
                '    else:\n'
                '        weak_pos = f"弱市轻仓 ≤{min(8, max(5, int(cash_pct)))}%（可优先由弱势旧仓置换）"\n'
                '        swing_added += add_wl(b_rebound_picks, "CORE_B_REBOUND", "V3.5·核心急跌B反", 1, weak_pos)\n'
                '        if len(new_wl) < MAX_DAILY_PICKS:\n'
                '            dragon_added += add_wl(dragon_pullback_picks, "DRAGON_PULLBACK", "V3.5·龙回头缩量踩线", 1, weak_pos)\n'
                '        if len(new_wl) < MAX_DAILY_PICKS and uzi_low_picks:\n'
                '            swing_added += add_wl(uzi_low_picks, "UZI_LOW_VOL", "V3.5·UZI低位倍量", 1, weak_pos)',
            ),
            ('"version": "V3.4",', '"version": "V3.5.2",'),
            ('headline = f"盘后V3.4｜空仓观望 ({short_dt})"', 'headline = f"盘后V3.5.2｜空仓观望 ({short_dt})"'),
            ('headline = f"盘后V3.4｜精选{len(new_wl)}只 ({short_dt})"', 'headline = f"盘后V3.5.2｜精选{len(new_wl)}只 ({short_dt})"'),
            (
                '    overview_block = "\\n".join(\n'
                '        [\n'
                '            f"- **数据日期**：{latest_date}（覆盖 {scanned_ok} 只｜耗时 {time.time()-t0:.0f}s）",\n'
                '            f"- **仓位基准**：总持仓约 **{total_pos_pct:.0f}%** / 现金约 **{cash_pct:.0f}%**",\n'
                '            f"- **大盘环境**：{env_label}",\n'
                '            f"- **短线情绪**：{sentiment[\'summary_line\']}",\n'
                '            f"- **恐慌雷达**：{panic_banner}",\n'
                '            f"- **美股参考**：{us_line}",\n'
                '        ]\n'
                '    )',
                '    ov_lines = [\n'
                '        f"- **数据日期**：{latest_date}（耗时 {time.time()-t0:.0f}s）",\n'
                '        f"- **仓位基准**：总持仓约 **{total_pos_pct:.0f}%** / 现金约 **{cash_pct:.0f}%**",\n'
                '        f"- **大盘环境**：{env_label}",\n'
                '        f"- **短线情绪**：{sentiment[\'summary_line\']}",\n'
                '    ]\n'
                '    if panic_active:\n'
                '        ov_lines.append(f"- **恐慌雷达**：{panic_banner}")\n'
                '    ov_lines.append(f"- **美股参考**：{us_line}")\n'
                '    ov_lines.append("- **V3.5风控红线**：允许原仓位内做T｜单票浮亏超 **-8%** 禁加仓熔断｜**-12%** 硬止血")\n'
                '    overview_block = "\\n".join(ov_lines)\n'
                '    weak_holds = [s["name"] for s in core_trends if pos_weights.get(s["tx_code"], 0.0) > 0 and not s.get("allow_pos_t", False)]\n'
                '    if weak_holds and new_wl:\n'
                '        rebalance_tip = (\n'
                '            f"- **跨板块去弱留强建议**：当前偏弱持仓（{\'\u3001\'.join(weak_holds)}）可借盘中反抽至 60m MA55 附近分批减仓，"\n'
                '            f"腾出资金置换至明日 V3.5 低位信号（{\'\u3001\'.join(x[\'name\'] for x in new_wl)}），不额外拉高总仓位。"\n'
                '        )\n'
                '    else:\n'
                '        rebalance_tip = "- 暂无跨板块强制调仓建议，按现有仓位节奏与反T/止损线执行。"',
            ),
            (
                '            "### 三、盘面参考池（仅感知主线，不自动开仓）",\n'
                '            f"#### 1. 产业主线波段候选（共 {len(swing_candidates)} 只）",\n'
                '            fmt(swing_candidates, 3),\n'
                '            f"#### 2. 短线擒龙·二板确认（门控：{\'开启\' if dragon_env_allow else \'关闭\'}｜共 {len(opt_dragon2b)} 只）",\n'
                '            fmt(opt_dragon2b, 3, show_zt=True),\n'
                '            f"#### 3. 短线擒龙·干净早首板（共 {len(opt_short2)} 只）",\n'
                '            fmt(opt_short2, 3, show_zt=True),',
                '            "### 三、跨板块调仓建议",\n'
                '            rebalance_tip,\n'
                '            "### 四、V3.5 非追高参考池（距MA55≤12%｜已屏蔽北交所30cm）",\n'
                '            f"#### 1. UZI 低位倍量（共 {len(uzi_low_picks)} 只）",\n'
                '            fmt(uzi_low_picks, 3),\n'
                '            f"#### 2. Sequoia 停机坪（共 {len(apron_picks)} 只）",\n'
                '            fmt(apron_picks, 3),\n'
                '            f"#### 3. 龙回头缩量踩线（共 {len(dragon_pullback_picks)} 只）",\n'
                '            fmt(dragon_pullback_picks, 3),\n'
                '            f"#### 4. 核心活跃股急跌 B 反（共 {len(b_rebound_picks)} 只）",\n'
                '            fmt(b_rebound_picks, 3),',
            ),
        ],
        "V3.5非追高引擎+调仓+精简",
    )

    print("\n=== 3. 运行离线单元测试验证 ===")
    res = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=str(BASE))
    if res.returncode != 0:
        raise SystemExit(res.returncode)

    print("\n=== 4. 自动提交并推送到 git dev 分支 ===")
    subprocess.run(["git", "add", "market_radars.py", "sentiment_pool.py", "intraday_minute_monitor.py", "daily_scanner.py", "upgrade_v34.py"], cwd=str(BASE), check=False)
    subprocess.run(["git", "commit", "-m", "feat(v3.5.2): dynamic pos-T exit, anti-chase, 60m anti-T, 1.5x radar & remove win tasks"], cwd=str(BASE), check=False)
    subprocess.run(["git", "push", "origin", "dev"], cwd=str(BASE), check=False)
    print("\n[V3.5.2 更新完成，Windows 定时任务已移除！]")


if __name__ == "__main__":
    main()