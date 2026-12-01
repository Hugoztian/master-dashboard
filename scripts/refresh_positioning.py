#!/usr/bin/env python3
"""Refresh the hedge-fund positioning proxy used by the master dashboard.

Writes positioning-data.js (window.HF_POS) next to index.html.
Public proxies only — this is NOT Goldman Sachs Prime Book data.

Series
  beta : 63-trading-day rolling beta to SPY (x100, i.e. % beta-adjusted exposure)
         of an equal-weight basket of public hedge-fund trackers:
         HDG (ProShares Hedge Replication, tracks HFRI Fund Weighted Composite model),
         QAI (NYLI/IQ Hedge Multi-Strategy Tracker), FTLS (First Trust Long/Short Equity).
         Daily prices: Yahoo Finance chart API (adjusted close).
  cftc : CFTC Traders in Financial Futures (futures only), Leveraged Funds net
         position in E-mini S&P 500 + E-mini Nasdaq-100, notional-weighted, % of
         open interest. Weekly (Tuesday positions, published Friday).
         Source: publicreporting.cftc.gov dataset gpe5-46if; index levels from Yahoo (^GSPC, ^NDX), FRED as fallback.

If any source fails, the previous series in positioning-data.js is kept and the
script still exits 0 so the daily dashboard refresh is never blocked.
Usage: python3 scripts/refresh_positioning.py   (run from the repo root or anywhere)
"""
import csv, io, json, os, re, sys, time, urllib.request
from datetime import datetime, timezone, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "positioning-data.js")
START = "2021-09-01"          # warm-up for the 63-day window; chart shows 2022+
SHOW_FROM = "2022-01-01"
WIN = 63
BASKET = ["HDG", "QAI", "FTLS"]
UA = {"User-Agent": "Mozilla/5.0 (master-dashboard refresh)"}
SGT = timezone(timedelta(hours=8))


def get(url, tries=2):
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=45) as r:
                return r.read().decode("utf-8")
        except Exception as e:  # noqa
            err = e
            time.sleep(2 * (i + 1))
    raise err


def yahoo(t):
    p1 = int(datetime.fromisoformat(START).replace(tzinfo=timezone.utc).timestamp())
    p2 = int(time.time()) + 86400
    d = json.loads(get(f"https://query1.finance.yahoo.com/v8/finance/chart/{t}?period1={p1}&period2={p2}&interval=1d"))
    r = d["chart"]["result"][0]
    ny = timezone(timedelta(hours=-5))
    out = {}
    for ts, c in zip(r["timestamp"], r["indicators"]["adjclose"][0]["adjclose"]):
        if c is not None:
            out[datetime.fromtimestamp(ts, ny).strftime("%Y-%m-%d")] = c
    return out


def beta_series():
    px = {t: yahoo(t) for t in ["SPY"] + BASKET}
    dates = sorted(set(px["SPY"]).intersection(*[px[t] for t in BASKET]))
    ret = {t: [px[t][dates[i]] / px[t][dates[i - 1]] - 1 for i in range(1, len(dates))] for t in px}
    dates = dates[1:]
    rows = []
    for i in range(WIN - 1, len(dates)):
        m = ret["SPY"][i - WIN + 1:i + 1]
        mm = sum(m) / WIN
        var = sum((x - mm) ** 2 for x in m)
        bs = []
        for t in BASKET:
            y = ret[t][i - WIN + 1:i + 1]
            ym = sum(y) / WIN
            bs.append(sum((a - mm) * (b - ym) for a, b in zip(m, y)) / var)
        if dates[i] >= SHOW_FROM:
            rows.append([dates[i], round(100 * sum(bs) / len(bs), 1)])
    if len(rows) < 500:
        raise RuntimeError("beta series too short")
    return rows


def fred(ids):
    txt = get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={','.join(ids)}&cosd={START}")
    out = {i: {} for i in ids}
    for row in csv.DictReader(io.StringIO(txt)):
        d = row.get("observation_date") or row.get("DATE")
        for i in ids:
            try:
                out[i][d] = float(row[i])
            except (ValueError, KeyError, TypeError):
                pass
    return out


def last_on_or_before(series, d):
    ks = [k for k in series if k <= d]
    return series[max(ks)] if ks else None


def cftc_series():
    try:
        spx, ndx = yahoo("%5EGSPC"), yahoo("%5ENDX")
    except Exception:
        lv = fred(["SP500", "NASDAQ100"])
        spx, ndx = lv["SP500"], lv["NASDAQ100"]
    mk = {"13874A": (50, spx), "209742": (20, ndx)}
    by = {}
    for code, (mult, idx) in mk.items():
        q = ("https://publicreporting.cftc.gov/resource/gpe5-46if.json?$select=report_date_as_yyyy_mm_dd,"
             "open_interest_all,lev_money_positions_long,lev_money_positions_short"
             f"&$where=cftc_contract_market_code='{code}'%20AND%20report_date_as_yyyy_mm_dd>='{SHOW_FROM}'"
             "&$order=report_date_as_yyyy_mm_dd&$limit=5000")
        for r in json.loads(get(q)):
            d = r["report_date_as_yyyy_mm_dd"][:10]
            p = last_on_or_before(idx, d)
            if p is None:
                continue
            n = mult * p
            a = by.setdefault(d, [0.0, 0.0, 0])
            a[0] += (float(r["lev_money_positions_long"]) - float(r["lev_money_positions_short"])) * n
            a[1] += float(r["open_interest_all"]) * n
            a[2] += 1
    rows = [[d, round(100 * a[0] / a[1], 1)] for d, a in sorted(by.items()) if a[2] == 2]
    if len(rows) < 150:
        raise RuntimeError("cftc series too short")
    return rows


def load_prev():
    try:
        txt = open(OUT, encoding="utf-8").read()
        return json.loads(re.search(r"window\.HF_POS\s*=\s*(\{.*\});?\s*$", txt, re.S).group(1))
    except Exception:
        return {}


def main():
    prev = load_prev()
    data = dict(prev) if prev else {}
    notes = []
    for key, fn in [("beta", beta_series), ("cftc", cftc_series)]:
        try:
            rows = fn()
            data[key] = {"rows": rows, "asOf": rows[-1][0], "fetched": datetime.now(SGT).strftime("%Y-%m-%d %H:%M SGT")}
            print(f"{key}: {len(rows)} points, last {rows[-1]}")
        except Exception as e:
            notes.append(f"{key} refresh failed: {e}")
            print(f"WARNING {key} refresh failed, keeping previous: {e}", file=sys.stderr)
    data["built"] = datetime.now(SGT).strftime("%Y-%m-%d %H:%M SGT")
    data["warnings"] = notes
    if "beta" not in data and "cftc" not in data:
        print("No data at all; not writing file", file=sys.stderr)
        return 0
    with open(OUT, "w", encoding="utf-8") as f:
        f.write("// Generated by scripts/refresh_positioning.py — public proxies, NOT Goldman Sachs Prime Book data.\n")
        f.write("window.HF_POS=" + json.dumps(data, separators=(",", ":")) + ";\n")
    print("wrote", OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
