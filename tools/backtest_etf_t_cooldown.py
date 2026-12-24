"""ETF T alerts, research only. Frozen public quote files, no config or network."""
from pathlib import Path
import hashlib
import sys

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from aaa_core.rebound import structure_series

CACHE = ROOT / "minute_cache" / "research"
PARAM = {"sz159952": (1.5, -2.8), "sh588170": (1.6, -3.0)}
BROAD = ["sz159952", "sh588000", "sh510300", "sh512100"]
CUT = "2026-12-01"
GAPS = (3.5, 2, 1.5, 1.25, 1)
FEE = 0.02  # percentage points, round trip
TICK = 0.001


def load():
    frames = []
    for key in ("", "broad_", "d_", "h_"):
        p = CACHE / f"etf_t_{key}20261224.csv.gz"
        print(p.name, hashlib.sha256(p.read_bytes()).hexdigest()[:16])
        frames.append(pd.read_csv(p))
    a, b, d, h = frames
    for df in (d, h):
        df["code"] = df.symbol.str[-2:].str.lower() + df.symbol.str[:6]
        df["date"] = df.t.str[:10]
    q = pd.concat([a, b], ignore_index=True)
    q["date"] = q.day.str[:10]
    q["tm"] = q.day.str[11:13].astype(int)*60 + q.day.str[14:16].astype(int)
    assert not q.duplicated(["mins", "code", "day"]).any()
    assert (q.volume > 0).all() and (q.amount > 0).all()
    assert (q.low <= q[["open","close"]].min(axis=1)).all()
    assert (q.high >= q[["open","close"]].max(axis=1)).all()
    # Exclude the truncated first session in each API response.
    q = q[q.date > q.groupby(["code","mins"]).date.transform("min")].copy()
    for (k, code), g in q.groupby(["mins","code"]):
        times = [*range(570+k,691,k), *range(780+k,901,k)]
        if k == 1:  # closing auction has just one print at 15:00
            times = [x for x in times if x not in (898,899)]
        assert all(x.tm.tolist() == times for _, x in g.groupby("date"))
        if code in PARAM:
            end = g[g.tm == 900].set_index("date").close
            db = h[h.code == code].groupby("date").raw_close.last()
            assert (end == db.loc[end.index]).all()
    for code in PARAM:
        matched = q[q.code == code].pivot(index="day", columns="mins", values="close")
        for k in (1, 5):
            assert (matched[k]-matched[15]).dropna().abs().max() == 0
        hourly = h[h.code == code].set_index("t").raw_close
        overlap = (matched[5]-hourly).dropna()
        assert len(overlap) == 164 and overlap.abs().max() == 0
    g = q.groupby(["mins","code","date"])
    q["cumvol"] = g.volume.cumsum()
    q["vwap"] = g.amount.cumsum()/q.cumvol
    q["floor"] = g.low.cummin()
    return q, d, h


def states(q, d, h):
    """Before opening use yesterday. At quarter hours use indicative hourly MA."""
    out = {}
    for code, bars in q[q.mins == 15].groupby("code"):
        day = d[d.code == code].set_index("date")
        hourly = h[h.code == code].copy()
        hourly["ma"] = hourly.close.rolling(55).mean()
        day = day.join(structure_series(day))
        day["ma"] = day.close.rolling(55).mean()
        day["raw"] = hourly.groupby("date").raw_close.last()
        day = day.shift()
        vol = bars.pivot(index="date", columns="tm", values="cumvol")
        hist = vol.rolling(20).mean().shift()
        m15 = []
        for date, rows in bars.groupby("date"):
            y = day.loc[date]
            # 588170 units changed on 07-06. Skip that symbol-day for signals.
            scale = y.raw / y.close
            if code == "sh588170" and date == "2026-07-06":
                scale /= 3
            z = hourly[hourly.date < date]
            hour = z.close.iloc[-60:].tolist()
            ma = round(z.ma.iloc[-1], 4)*scale
            dm = round(y.ma, 4)*scale
            dk = y.close > y.ma
            ok = dk and hour[-1] > z.ma.iloc[-1] and z.ma.iloc[-1] >= z.ma.iloc[-3]*.999
            below = 0  # initialized from trailing completed hours below MA
            for a in z.iloc[-2:][::-1].itertuples():
                if a.close >= a.ma:
                    break
                below += 1
            lower = round(y.lower*scale, 3)
            upper = round(y.upper*scale, 3)
            heavy = False
            out[code,date,570] = (ok, ma, False, False, heavy, y, lower, upper)
            for r in rows.itertuples():
                p = r.close
                prev = dk
                dk = p > dm
                buf = hour + [p/scale]
                ma = sum(buf[-55:])/55*scale
                ok = dk and p > ma and ma >= sum(buf[-57:-2])/55*scale*.999
                if r.tm in (630,690,840,900):
                    below = below + 1 if p < ma else 0
                    hour.append(p/scale)
                brk = (prev and not dk) or below == 2 and r.tm in (630,690,840,900)
                m15.append(p/scale)
                full = (ok and len(m15) >= 57 and p/scale > sum(m15[-55:])/55
                        and sum(m15[-55:]) >= sum(m15[-57:-2])*.999)
                if p > upper and r.floor >= lower and not y.broken and r.cumvol >= 1.5*hist.loc[date,r.tm]:
                    heavy = True
                out[code,date,r.tm] = (ok, ma, brk, full, heavy, y, lower, upper)
    gate = {}
    for date, bars in q[(q.code == "sz159952") & (q.mins == 15)].groupby("date"):
        block = sum(not out[c,date,570][0] for c in BROAD) >= 2
        gate[date,570] = block
        for tm in bars.tm:
            ss = [out[c,date,tm] for c in BROAD]
            if any(x[2] for x in ss):
                block = True
            if all(x[3] for x in ss):
                block = False
            gate[date,tm] = block
    return out, gate


def replay(k, code, date, g, out, gate):
    v, stop = PARAM[code]
    y = out[code,date,570][5]
    prices = dict(zip(g.tm, g.close))
    seq = []
    risk = False
    for bar in g.itertuples():
        p, t = bar.close, bar.tm
        node = t//15*15
        if node == 780:
            node = 690
        allowed, ma, _, _, breakout, _, lo, hi = out[code,date,node]
        pct = 100*(p/y.raw-1)
        dev = 100*(p/bar.vwap-1)
        # 15m stress test uses one bar, never interpolates a 5m print.
        delta = 100*(p-prices.get(t-max(5,k),p))/y.raw
        risk |= pct <= stop
        locked = y.broken or bar.floor < lo
        allow = allowed and not locked
        atrisk = risk or t > 895
        pressure = not allow and t >= 580 and y.raw < ma*.998 and p >= ma*.995 and pct >= .8
        pop = dev >= v and pct >= 1.2 and not (allow and breakout)
        sell = not atrisk and (pop or pressure)
        normal = allow and pct <= -1.5 and dev <= -v
        dip = ((y.rebound and t <= 630 and pct <= -1)
               or (not y.rebound and t <= 840 and pct <= -1.8 and dev <= -.8 and p > bar.floor*1.002))
        dip = dip and bar.floor > y.raw*(1+stop/100)
        buy = (normal or dip) and not (atrisk or locked or gate[date,node] or sell)
        seq.append(dict(t=t, p=p, op=bar.open, risk=risk, sell=sell, buy=buy,
                        raw=(normal or dip) and not (atrisk or locked or sell), dev=dev, delta=delta,
                        reason="MA55" if pressure else "VWAP"))
    return seq


def alerts(s, kind, mins, move, up_only=False):
    ids = []
    for i, x in enumerate(s):
        if not x[kind]:
            continue
        if ids:
            last = s[ids[-1]]
            if up_only and x["p"] <= last["p"]:
                continue
            if x["t"]-last["t"] < mins or abs(x["p"]/last["p"]-1)*100 < move:
                continue
        ids.append(i)
    return ids


def reverse(s, i, gap, repeat=()):
    """First unit only. Re-entry trigger uses quote, P&L uses next executable open."""
    ref = s[i]["p"]
    sold = s[i+1]["op"]
    low = ref
    hit = touch = False
    buyback = s[-1]["p"]
    for j in range(i+1, len(s)-1):
        x = s[j]
        if x["risk"] or x["t"] > 895:
            break
        p = x["p"]
        low = min(low, p)
        ready = (1-p/ref)*100 >= gap
        touch |= ready
        bounce = (p/low-1)*100
        if ready and ((x["t"] >= 810 and (bounce >= .4 or x["delta"] >= .15))
            or (x["t"] >= 660 and x["dev"] < 0 and bounce >= .8 and x["delta"] >= .35)):
            buyback = s[j+1]["op"]
            hit = True
            break
        if j in repeat:  # live updates its reference after checking re-entry
            ref = low = p
    net = (sold-buyback)/sold*100-FEE
    return dict(gap=gap, touch=touch, hit=hit, sold=sold, close=s[-1]["p"], net=net, stress=net-200*TICK/sold,
                extra=(s[-1]["p"]-buyback)/sold*100, reason=s[i]["reason"])


def second_buy(s, i, mins, kind="buy"):
    """Separate observation. No averaging down or doubling prior size."""
    first = s[i]
    low = first["p"]
    for j in range(i+1,len(s)-1):
        x = s[j]
        low = min(low,x["p"])
        if (x["t"]-first["t"] >= mins and x[kind] and low <= first["p"]*.995
            and x["p"] < first["p"] and (x["p"] >= low*1.004 or x["delta"] >= .15)):
            return j


def run():
    q,d,h = load()
    out, gate = states(q,d,h)
    rows, sales = [], []
    for (k, c, date), g in q[q.code.isin(PARAM)].groupby(["mins","code","date"]):
        if c == "sh588170" and date == "2026-07-06":
            continue
        s = replay(k,c,date,g,out,gate)
        ids = alerts(s,"sell",15,1.2)
        buys = alerts(s,"buy",15,0)
        raw = alerts(s,"raw",15,0)
        info = dict(k=k,c=c,date=date,period="early" if date<CUT else "late")
        row = dict(**info, sell=int(bool(ids)), buy=int(bool(buys)), raw=int(any(x["raw"] for x in s)))
        for m in (10,15,30):
            for dist in (1.2,.6):
                aa = alerts(s,"sell",m,dist)
                row[f"S{m}_{dist}"] = len(aa)
                row[f"up{m}_{dist}"] = len(alerts(s,"sell",m,dist,True))
                row[f"lower{m}_{dist}"] = sum(s[j]["p"] < s[i]["p"] for i,j in zip(aa,aa[1:]))
            row[f"ungated{m}"] = int(bool(raw) and second_buy(s,raw[0],m,"raw") is not None)
            row[f"B{m}"] = int(bool(buys) and second_buy(s,buys[0],m) is not None)
        if ids:
            for gap in GAPS:
                events = reverse(s,ids[0],gap)
                # First re-entry under a rolling reference. No assumed extra sells.
                rolling = reverse(s,ids[0],gap,ids[1:])
                sales.append(dict(**info, **events, rolling_hits=rolling["hit"],
                                  adverse=rolling["hit"] and rolling["net"] < 0))
        rows.append(row)
    return pd.DataFrame(rows), pd.DataFrame(sales)


def paired(deals):
    """Resample complete signal dates, not the two ETFs independently."""
    wide = deals[deals.k == 5].pivot(index=["date","c"], columns="gap", values="net")
    change = wide.subtract(wide[3.5],axis=0)
    by_day = change.groupby(level="date")
    sums = by_day.sum().to_numpy()
    counts = by_day.size().to_numpy()
    take = np.random.default_rng(42).integers(len(counts),size=(10000,len(counts)))
    diff = sums[take].sum(axis=1)/counts[take].sum(axis=1)[:,None]
    print("Paired difference, percentage points vs 3.5%, clustered by date")
    print(pd.DataFrame({"avg":change.mean(), "lo":np.quantile(diff,.025,axis=0),
                        "hi":np.quantile(diff,.975,axis=0)}).round(4))


def summary(x):
    return pd.Series(dict(n=len(x),ratio=x.net[x.net>0].mean()/-x.net[x.net<0].mean(),touch=x.touch.sum(),hit=x.hit.sum(),
                          roll=x.rolling_hits.sum(),adverse=x.adverse.sum(),wins=(x.net>0).sum(),
                          net=x.net.mean(),stress=x.stress.mean(),worst=x.net.min(),
                          delta=x.extra.mean(),better=(x.extra>0).sum(),worse=(x.extra<0).sum()))


if __name__ == "__main__":
    days, deals = run()
    paired(deals)
    print(days.drop(columns=["date","period"]).groupby(["k","c"]).sum().T)
    for group in (["k","gap"],["k","c","gap"],["k","period","gap"],["k","reason","gap"]):
        print(deals.groupby(group,sort=False).apply(summary).round(4).to_string())

    prime = deals[deals.k == 5]
    print("5m net, matched re-entry triggers only")
    print(prime[prime.hit].groupby("gap").net.agg(["size","mean","min"]))
    print("5m by signal date, equal weights within date")
    print(prime.groupby(["gap","date"]).net.mean().groupby("gap").agg(["size","mean"]))
    print("5m worst baseline outcomes, diagnostic only")
    print(prime[prime.gap == 3.5].nsmallest(4,"net")[["c","date","sold","close","net"]])
    print("5m excluding Nov 04 & 27, diagnostic only")
    print(prime[~prime.date.isin(["2026-11-04","2026-11-27"])].groupby("gap").net.mean())
