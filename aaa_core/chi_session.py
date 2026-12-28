"""池哥哥双票观察。只产生观察事件，不写实盘持仓、交易预算或做 T 状态。"""
from decimal import Decimal, ROUND_HALF_UP
from math import isfinite
from statistics import median


def active(data, day):
    plan = data.get("session") or {}
    if not isinstance(plan, dict) or plan.get("date") != day:
        return None
    pool = {x["tx_code"] for x in data["stocks"] if x.get("style") == "observe_only"}
    if (plan.get("limit_watch"), plan.get("dip_watch")) != ("sz002104", "sz300508"):
        return None
    return plan if pool == {"sz002104", "sz300508"} else None


def overview(plan):
    return ("### 池哥哥 · 双票观察\n\n"
            "- 恒宝股份　未涨停开或盘中开板即提示预期落空。涨停开也不等于全天一字。\n"
            f"- 网安　四只样本至少三只高开 {plan['high_gap']:g}% 才算强开。强弱均不追买。\n"
            f"- 维宏股份　跌至 {plan['dip_pct']:g}% 后等企稳，另看机器人能否走强。仅观察原仓做 T。")


def valid(q, now):
    if not q or q.get("quote_date") != now.strftime("%Y%m%d"):
        return False
    stamp = str(q.get("quote_time", ""))
    if len(stamp) != 6 or not stamp.isdigit():
        return False
    try:
        t = now.replace(hour=int(stamp[:2]), minute=int(stamp[2:4]), second=int(stamp[4:]))
        for field in ("open", "prev_close", "price"):
            if not 0 < float(q.get(field, 0)) < float("inf"):
                return False
    except (TypeError, ValueError):
        return False
    return (("092500" <= stamp <= "113059" or "130000" <= stamp <= "150059")
            and -15 <= (now - t).total_seconds() <= 180)


def pct(q, key="price"):
    return 100 * (q[key] / q["prev_close"] - 1)


def events(plan, quotes, now, mem, sent, risk, defensive):
    """同一交易日内各类事件独立去重。只有发送成功的键才能出现在 sent 中。"""
    hm = now.hour * 100 + now.minute
    if (not plan or now.strftime("%Y-%m-%d") != plan["date"] or now.weekday() >= 5
            or not (925 <= hm <= 1130 or 1300 <= hm <= 1500)):
        return []
    live = {c: q for c, q in quotes.items() if valid(q, now)}
    hb, wh = plan["limit_watch"], plan["dip_watch"]
    result = []

    def add(kind, code, title, body):
        key = "CHI_" + kind
        if key not in sent:
            result.append((key, code, title, body))

    h = live.get(hb)
    if h:
        cap = float((Decimal(str(h["prev_close"])) * Decimal("1.10")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP))
        opening = h["open"]
        at_limit = abs(opening - cap) < .005
        info = f"开盘 **{opening:.2f}**（{pct(h,'open'):+.2f}%），按昨收推算涨停价 **{cap:.2f}**。"
        if hm <= 935:
            title = "恒宝涨停开·继续盯开板" if at_limit else "恒宝未涨停开·一字预期落空"
            action = "只确认开盘，尚不能确认全天一字。" if at_limit else "按池哥哥原计划触发离场观察，未持有不接力。"
            add("HB_OPEN", hb, title, info + "\n\n" + action + " 网安今日不新开仓。")
        low = h.get("low") or h["price"]
        if at_limit and h["quote_time"] >= "093000" and (0 < low < cap-.005 or h["price"] < cap-.005):
            back = h["price"] >= cap-.005
            add("HB_BREAK", hb, "恒宝曾开板·已回到涨停价" if back else "恒宝开板·一字预期失效",
                f"涨停开后最低 **{min(low,h['price']):.2f}**，现价 **{h['price']:.2f}**。回到涨停价也不恢复一字判断。只看风险，不追买。")
    elif 931 <= hm <= 935:
        add("HB_MISSING", hb, "恒宝开盘数据待核对", "未取得有效当日开盘价，不能判断是否涨停开。")

    basket = [live[c] for c in plan["cyber"] if c in live]
    strong = sum(pct(q, "open") >= plan["high_gap"] - 1e-8 for q in basket)
    if hm <= 935 and len(basket) >= 3:
        # 缺一个样本且正好两票强开时，结果仍不确定。
        known = strong >= 3 or len(basket) == 4 or strong < 2
        if known:
            gaps = median(pct(q,"open") for q in basket)
            add("CYBER_OPEN", hb, "网安样本强开·不追" if strong >= 3 else "网安开盘低于强开预期",
                f"天融信、格尔软件、绿盟科技、安恒信息中，收到 {len(basket)}/4 只报价，"
                f"{strong} 只高开至少 {plan['high_gap']:g}%，有效样本开盘中位数 {gaps:+.2f}%。"
                "强开不追，弱开不抄底。")
    if 931 <= hm <= 935 and "CHI_CYBER_OPEN" not in sent and not any(e[0]=="CHI_CYBER_OPEN" for e in result):
        add("CYBER_MISSING", hb, "网安竞价样本不足", "暂不能确认强弱，维持仅观察。")

    w = live.get(wh)
    if not w or w["quote_time"] < "093000" or hm > 1455:
        return result
    p, low = w["price"], w.get("low", 0)
    if not (0 < low <= p and isfinite(low)):
        return result
    change = pct(w)
    invalidated = "CHI_WH_STABLE" in sent and low < mem.get("support_low", 0)
    if risk or invalidated:
        if invalidated:
            add("WH_RISK", wh, "维宏跌破企稳低点",
                f"回稳时低点 **{mem['support_low']:.2f}**，最新日低 **{low:.2f}**。本轮观察失效，停止低吸观察。")
        elif mem.get("armed"):
            add("WH_RISK", wh, "维宏水下观察失效", "已触发结构或跌幅风控，停止本轮低吸观察。")
        mem["locked"] = True
        return result
    if mem.get("locked"):
        return result
    if change <= plan["dip_pct"] + 1e-8 and hm <= 1445:
        mem["armed"] = True
        add("WH_DIP", wh, "维宏进入水下观察区",
            f"现价 **{p:.2f}**（{change:+.2f}%），日低 **{low:.2f}**。尚未确认企稳，不因下跌直接加仓。")
    if not (w.get("vwap_valid") and 0 < w.get("vwap", 0) < float("inf")):
        mem.pop("prev", None)
        return result
    v = w["vwap"]
    stamp = int(w["quote_time"][:2])*3600 + int(w["quote_time"][2:4])*60 + int(w["quote_time"][4:])
    prev = mem.get("prev")
    if prev and stamp <= prev[0]:
        return result
    mem["prev"] = [stamp, p, low]
    steady = (prev and 45 <= stamp-prev[0] <= 150 and low >= prev[2] and p > prev[1])
    if (mem.get("armed") and steady and hm <= 1445 and change < 0 and p >= low*1.008
            and p >= v*.995 and "CHI_WH_DIP" in sent):
        mem["support_low"] = low
        add("WH_STABLE", wh, "维宏水下回稳·原仓T观察",
            f"现价 **{p:.2f}**（{change:+.2f}%），较低点反弹 **{(p/low-1)*100:.2f}%**，均价 {v:.2f}。"
            + ("宽基防守，暂停常规正T，仅观察。" if defensive else "仅供有可卖底仓时对照，不追加预算。"))
    robot = live.get(plan["robot"])
    if robot and steady and hm >= 935 and len(basket) >= 3 and p >= v:
        cyber = median(pct(q) for q in basket)
        r = pct(robot)
        if cyber <= 0 and r >= 1 and r-cyber >= 1.5:
            add("ROBOT", wh, "网安转弱、机器人走强·维宏站上均价",
                f"网安样本中位数 {cyber:+.2f}%，机器人 ETF {r:+.2f}%，维宏 {p:.2f}，均价 {v:.2f}。"
                "仅为相对强弱变化，不能证明资金换仓。")
    return result
