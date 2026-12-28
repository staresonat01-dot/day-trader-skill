#!/usr/bin/env python3
"""Daily backtester: test one trading rule on many stocks, after costs.

    python3 backtest.py fetch AAPL MSFT KO        # download daily history (and SPY)
    python3 backtest.py run AAPL MSFT KO          # backtest, final 30% held back
    python3 backtest.py run AAPL MSFT KO --holdout-test   # the held-back part, once

Standard library only. It reads prices and does arithmetic; it cannot trade.
"""

import argparse
import csv
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from strategies import STRATEGIES

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
UA = "day-trader-skill/2.0"
URL = "https://query2.finance.yahoo.com/v8/finance/chart/%s?period1=%d&period2=%d&interval=1d"
FIELDS = ["date", "open", "high", "low", "close", "volume"]
YEAR = 252  # trading days
_urlopen = urllib.request.urlopen  # tests swap this


class Problem(Exception):
    """Something to tell the user in one line."""


class Busy(Problem):
    """Yahoo is rate-limiting us: stop asking."""


# ---------------------------------------------------------------- data

def symbol(text):
    s = text.strip().upper()
    if not re.match(r"^[A-Z0-9^][A-Z0-9.^=-]*$", s):
        raise Problem("%r is not a ticker" % text)
    return s


def day(text):
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not a date like 2020-01-31" % text)


def parse_yahoo(doc, sym, now):
    """Yahoo chart JSON -> bars adjusted for splits and dividends."""
    chart = doc.get("chart") or {}
    if chart.get("error") or not chart.get("result"):
        raise Problem("%s: Yahoo has no data (%s)" % (sym, (chart.get("error") or {}).get("description", "empty")))
    res = chart["result"][0]
    meta = res["meta"]
    if meta.get("dataGranularity") != "1d":
        raise Problem("%s: asked for daily bars, Yahoo sent %s" % (sym, meta.get("dataGranularity")))
    offset = meta.get("gmtoffset", 0)

    def local_day(ts):
        return (datetime(1970, 1, 1) + timedelta(seconds=ts + offset)).strftime("%Y-%m-%d")

    # today's bar is not final until the close
    regular = (meta.get("currentTradingPeriod") or {}).get("regular")
    unfinished = local_day(regular["start"]) if regular and now < regular["end"] else None
    quote = res["indicators"]["quote"][0]
    adj = (res["indicators"].get("adjclose") or [{}])[0].get("adjclose")
    if adj is None and res.get("timestamp"):
        raise Problem("%s: Yahoo sent no adjusted prices" % sym)
    rows = {}
    for i, ts in enumerate(res.get("timestamp") or []):
        prices = [quote[k][i] for k in ("open", "high", "low", "close")]
        d = local_day(ts)
        if d == unfinished or not adj[i] or not all(prices):
            continue
        k = adj[i] / prices[3]
        rows[d] = [p * k for p in prices] + [quote["volume"][i] or 0]
    if not rows:
        raise Problem("%s: Yahoo sent no usable daily bars" % sym)
    bars = {f: [] for f in FIELDS}
    for d in sorted(rows):
        for f, v in zip(FIELDS, [d] + rows[d]):
            bars[f].append(v)
    return bars, meta.get("currency")


def download(sym, since, now):
    start = int(datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp())
    req = urllib.request.Request(URL % (urllib.parse.quote(sym), start, int(now)), headers={"User-Agent": UA})
    for attempt in (1, 2):
        try:
            with _urlopen(req, timeout=30) as r:
                return parse_yahoo(json.loads(r.read().decode("utf-8")), sym, now)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt == 1:
                time.sleep(5)
                continue
            if e.code == 429:
                raise Busy("%s: Yahoo is rate-limiting this connection (HTTP 429). Stopped; wait a while and "
                           "run fetch again" % sym)
            raise Problem("%s: Yahoo answered HTTP %d%s" % (sym, e.code, " (no such ticker?)" if e.code == 404 else ""))
        except (OSError, ValueError) as e:
            raise Problem("%s: could not read Yahoo: %s" % (sym, e))


def save(folder, sym, bars):
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, sym + ".csv")
    with open(path + ".tmp", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(FIELDS)
        for i, d in enumerate(bars["date"]):
            w.writerow([d] + ["%.6f" % bars[f][i] for f in FIELDS[1:5]] + [int(bars["volume"][i])])
    os.replace(path + ".tmp", path)


def load(folder, sym):
    path = os.path.join(folder, sym + ".csv")
    if not os.path.isfile(path):
        raise Problem("no prices for %s yet: run  backtest.py fetch %s" % (sym, sym))
    bars = {f: [] for f in FIELDS}
    with open(path, newline="", encoding="utf-8") as fh:
        for n, row in enumerate(csv.DictReader(fh), 2):
            try:
                bars["date"].append(datetime.strptime(row["date"], "%Y-%m-%d").strftime("%Y-%m-%d"))
                for f in FIELDS[1:]:
                    bars[f].append(float(row[f]))
                if not all(0 < bars[f][-1] < math.inf for f in FIELDS[1:5]):
                    raise ValueError("prices must be above zero")
            except (KeyError, TypeError, ValueError) as e:
                raise Problem("%s line %d: %s" % (path, n, e))
    if not bars["date"]:
        raise Problem("%s has no rows" % path)
    if any(a >= b for a, b in zip(bars["date"], bars["date"][1:])):
        raise Problem("%s: dates must go up, one row per day" % path)
    return bars


def keep(bars, test):
    idx = [i for i, d in enumerate(bars["date"]) if test(d)]
    return {f: [bars[f][i] for i in idx] for f in FIELDS}


# ---------------------------------------------------------------- engine

def signals(rule, bars, params, sym="", check=True):
    """Run a rule, and prove it does not use later bars."""
    def call(b):
        n = len(b["date"])
        out = list(rule({f: list(b[f]) for f in FIELDS}, **params))
        if len(out) != n:
            raise Problem("%s: the rule returned %d signals for %d bars" % (sym, len(out), n))
        if any(s not in (0, 1, None) for s in out):
            raise Problem("%s: signals must be 1, 0 or None" % sym)
        return out

    full, n = call(bars), len(bars["date"])
    if check:
        # hide the later bars: every signal so far must stay the same
        for cut in sorted({n * k // 25 for k in range(1, 25)} | {n - 1}):
            if cut < 1:
                continue
            try:
                same = call({f: bars[f][:cut] for f in FIELDS}) == full[:cut]
            except IndexError:
                same = False
            if not same:
                raise Problem("%s: the rule looks into the future (its signals up to %s change when "
                              "later bars are hidden)" % (sym, bars["date"][cut - 1]))
    return full


def simulate(books, sigs, dates, cash=10000.0, fee=0.0, slip=0.0):
    """Trade each signal at the next day's open.

    Each stock has an equal slot (1 / number of stocks) of the account, set
    when it is bought and then left to run. No shorting, no borrowing. fee and
    slip are fractions of the trade, paid on every buy and every sell.
    """
    start_cash, slots = cash, len(books)
    index = {s: {d: i for i, d in enumerate(b["date"])} for s, b in books.items()}
    held, mark, trades, equity, exposure, costs = {}, {}, [], [], [], 0.0
    for d in dates:
        today = {s: index[s][d] for s in books if d in index[s]}
        want = {s: bool(i and sigs[s][i - 1]) for s, i in today.items()}  # yesterday's signal
        opens = {s: books[s]["open"][i] for s, i in today.items()}
        worth = cash + sum(p["shares"] * opens.get(s, mark[s]) for s, p in held.items())
        for s in sorted(today):
            if s in held and not want[s]:
                p = held.pop(s)
                gross = p["shares"] * opens[s]
                net = gross * (1 - slip) * (1 - fee)
                costs += gross - net
                cash += net
                trades.append({"ticker": s, "entry_date": p["date"], "exit_date": d,
                               "entry_price": p["price"], "exit_price": opens[s] * (1 - slip),
                               "pnl": net - p["spent"], "return": net / p["spent"] - 1})
        for s in sorted(today):
            if want[s] and s not in held:
                spend = min(worth / slots, cash)
                if spend <= 0:
                    continue
                price = opens[s] * (1 + slip)
                shares = spend / (price * (1 + fee))
                costs += spend - shares * opens[s]
                cash -= spend
                held[s] = {"shares": shares, "spent": spend, "date": d, "price": price}
        for s, i in today.items():
            mark[s] = books[s]["close"][i]
        invested = sum(p["shares"] * mark[s] for s, p in held.items())
        equity.append(cash + invested)
        exposure.append(invested / equity[-1])
    return {"dates": list(dates), "equity": equity, "trades": trades, "open": sorted(held),
            "costs": costs, "exposure": sum(exposure) / len(exposure), "start_cash": start_cash}


def metrics(run):
    curve = [run["start_cash"]] + run["equity"]
    rets = [b / a - 1 for a, b in zip(curve, curve[1:])]
    n = len(rets)
    mean = sum(rets) / n
    sd = math.sqrt(sum((r - mean) ** 2 for r in rets) / (n - 1)) if n > 1 else 0.0
    peak, drawdown = curve[0], 0.0
    for v in curve:
        peak = max(peak, v)
        drawdown = min(drawdown, v / peak - 1)
    growth = curve[-1] / curve[0]
    wins = [t for t in run["trades"] if t["pnl"] > 0]
    return {"total_return": growth - 1, "cagr": growth ** (YEAR / n) - 1, "max_drawdown": drawdown,
            "volatility": sd * math.sqrt(YEAR), "sharpe": mean / sd * math.sqrt(YEAR) if sd > 1e-12 else None,
            "trades": len(run["trades"]), "still_open": len(run["open"]),
            "win_rate": len(wins) / len(run["trades"]) if run["trades"] else None,
            "exposure": run["exposure"], "costs": run["costs"], "end_value": curve[-1]}


def backtest(books, bench, rule, params=None, bench_name="SPY", start=None, end=None, holdout=0.3,
             split=None, holdout_test=False, cash=10000.0, fee=0.0001, slip=0.0005):
    """Rule vs holding the benchmark vs holding the same stocks, on the same days."""
    params, notes = params or {}, []
    # the benchmark's calendar is the calendar; other days are dropped
    bench = keep(bench, lambda d: not end or d <= end)
    calendar = set(bench["date"])
    books = {s: keep(b, lambda d: d in calendar) for s, b in books.items()}
    for s, b in books.items():
        if not b["date"]:
            raise Problem("%s has no prices on %s's trading days" % (s, bench_name))
        if b["date"][-1] < bench["date"][-1]:
            notes.append("%s prices stop on %s; a position still open then is frozen at that price"
                         % (s, b["date"][-1]))

    # Start once the rule has enough history, so warm-up time in cash does not
    # count against it. Only whether signals exist is used here, not their value.
    ready = []
    for b in books.values():
        sig = signals(rule, b, params, check=False)
        ready += [b["date"][i + 1] for i in range(len(sig) - 1) if sig[i] is not None][:1]
    if not ready:
        raise Problem("not enough history for this rule: fetch more, or use shorter settings")
    first = max(min(ready), bench["date"][0], start or "")
    dates = [d for d in bench["date"] if d >= first]
    if split:
        cut = sum(d < split for d in dates)
    else:
        cut = len(dates) - int(len(dates) * holdout)
    held_back = dates[cut:]
    if holdout_test and not held_back:
        raise Problem("nothing is held back, so there is no holdout to test")
    dates = held_back if holdout_test else dates[:cut]
    if len(dates) < 20:
        raise Problem("only %d trading days to test: fetch more history or widen the dates" % len(dates))

    # the rule is never handed a bar from after the period being tested
    last = dates[-1]
    books = {s: keep(b, lambda d: d <= last) for s, b in books.items()}
    for s, b in books.items():
        if not b["date"] or b["date"][-1] < dates[0]:
            notes.append("%s has no prices in this period; its slot stays in cash" % s)
    sigs = {s: signals(rule, b, params, s) if b["date"] else [] for s, b in books.items()}

    def hold(group):
        return simulate(group, {s: [1] * len(b["date"]) for s, b in group.items()}, dates, cash, fee, slip)

    runs = {"strategy": simulate(books, sigs, dates, cash, fee, slip),
            "benchmark": hold({bench_name: bench}), "same_stocks": hold(books)}
    out = {"period": "holdout" if holdout_test else "development", "from": dates[0], "to": last,
           "days": len(dates), "holdout_from": held_back[0] if held_back else None,
           "metrics": {k: metrics(r) for k, r in runs.items()}, "notes": notes}
    if out["metrics"]["strategy"]["trades"] < 30:
        notes.append("only %d finished trades: too few to tell skill from luck"
                     % out["metrics"]["strategy"]["trades"])
    return out, runs


# ---------------------------------------------------------------- command line

ROWS = [("Total return", "total_return", "%"), ("Return per year", "cagr", "%"),
        ("Worst drawdown", "max_drawdown", "%"), ("Volatility per year", "volatility", "%"),
        ("Sharpe ratio", "sharpe", "x"), ("Finished trades", "trades", "n"), ("Win rate", "win_rate", "%"),
        ("Time invested", "exposure", "%"), ("Costs paid", "costs", "$"), ("End value", "end_value", "$")]


def show(v, kind):
    if v is None:
        return "-"
    return {"%": "%.1f%%" % (v * 100), "x": "%.2f" % v, "n": "%d" % v, "$": "${:,.0f}".format(v)}[kind]


def report(out, title, bench_name):
    m = out["metrics"]
    lines = [title, "%s period: %s to %s, %d trading days" % (out["period"].capitalize(), out["from"], out["to"], out["days"]),
             "", "%-20s %12s %12s %12s" % ("", "Strategy", "Hold " + bench_name, "Hold same")]
    for label, key, kind in ROWS:
        lines.append("%-20s %12s %12s %12s" % ((label,) + tuple(
            show(m[k][key], kind) for k in ("strategy", "benchmark", "same_stocks"))))
    lines.append("")
    if out["period"] == "development" and out["holdout_from"]:
        lines.append("Held back: everything from %s. When the rule is final, test it there ONCE "
                     "with --holdout-test." % out["holdout_from"])
    if out["period"] == "holdout":
        lines.append("This was the holdout. If you change the rule after seeing it, it is no longer a fair test.")
    lines += ["Note: " + n for n in out["notes"]]
    lines.append("A backtest is history, not a forecast. Not financial advice.")
    return "\n".join(lines)


def parse_params(items):
    out = {}
    for item in items:
        k, eq, v = item.partition("=")
        if not eq:
            raise Problem("--param needs name=value, got %r" % item)
        for kind in (int, float, str):
            try:
                out[k] = kind(v)
                break
            except ValueError:
                pass
    return out


def cmd_fetch(a):
    failed = 0
    for n, sym in enumerate(dict.fromkeys([symbol(t) for t in a.tickers] + [symbol(a.benchmark)])):
        if n:
            time.sleep(0.5)
        try:
            bars, currency = download(sym, a.since, time.time())
            save(a.data, sym, bars)
            print("%-6s %5d days, %s to %s%s" % (sym, len(bars["date"]), bars["date"][0], bars["date"][-1],
                  "" if currency == "USD" else "  (priced in %s: do not mix currencies)" % currency))
        except Problem as e:
            failed = 1
            print("FAILED " + str(e), file=sys.stderr)
            if isinstance(e, Busy):
                break
    return failed


def cmd_run(a):
    tickers = list(dict.fromkeys(symbol(t) for t in a.tickers))
    bench_name = symbol(a.benchmark)
    params = parse_params(a.param)
    if not 0 <= a.holdout < 1:
        raise Problem("--holdout is a fraction from 0 up to 1, like 0.3")
    if a.cash <= 0 or not 0 <= a.fee_bps < 10000 or not 0 <= a.slippage_bps < 10000:
        raise Problem("--cash must be above 0, and the costs from 0 to under 10000 bps")
    try:
        out, runs = backtest({s: load(a.data, s) for s in tickers}, load(a.data, bench_name),
                             STRATEGIES[a.strategy], params, bench_name, a.start, a.end, a.holdout, a.split,
                             a.holdout_test, a.cash, a.fee_bps / 1e4, a.slippage_bps / 1e4)
    except (TypeError, ValueError) as e:
        raise Problem("%s: %s" % (a.strategy, e))
    settings = "".join(" %s=%s" % kv for kv in sorted(params.items()))
    title = "%s%s on %s, costs %g bps a side" % (a.strategy, settings, ", ".join(tickers), a.fee_bps + a.slippage_bps)
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        with open(os.path.join(a.out, "summary.json"), "w", encoding="utf-8") as fh:
            json.dump(dict(out, title=title), fh, indent=2)
        with open(os.path.join(a.out, "equity.csv"), "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["date"] + list(runs))
            w.writerows(zip(runs["strategy"]["dates"], *[["%.2f" % v for v in r["equity"]] for r in runs.values()]))
        with open(os.path.join(a.out, "trades.csv"), "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, ["ticker", "entry_date", "exit_date", "entry_price", "exit_price", "pnl", "return"])
            w.writeheader()
            w.writerows(runs["strategy"]["trades"])
    print(json.dumps(dict(out, title=title), indent=2) if a.json else report(out, title, bench_name))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Daily backtester. Reads prices, never places orders.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn, text in (("fetch", cmd_fetch, "download daily prices"), ("run", cmd_run, "backtest a rule")):
        p = sub.add_parser(name, help=text)
        p.set_defaults(fn=fn)
        p.add_argument("tickers", nargs="+")
        p.add_argument("--benchmark", default="SPY")
        p.add_argument("--data", default=DATA, help="folder of price CSVs")
        if name == "fetch":
            p.add_argument("--since", type=day, default="2005-01-01")
            continue
        p.add_argument("--strategy", choices=sorted(STRATEGIES), default="sma_trend")
        p.add_argument("--param", action="append", default=[], metavar="NAME=VALUE")
        p.add_argument("--start", type=day)
        p.add_argument("--end", type=day)
        p.add_argument("--holdout", type=float, default=0.3, help="last fraction to hold back (default 0.3)")
        p.add_argument("--split", type=day, help="hold back from this date instead")
        p.add_argument("--holdout-test", action="store_true", help="test on the held-back part")
        p.add_argument("--cash", type=float, default=10000.0)
        p.add_argument("--fee-bps", type=float, default=1.0, help="fee per side, 1 bp = 0.01%% (default 1)")
        p.add_argument("--slippage-bps", type=float, default=5.0, help="slippage per side (default 5)")
        p.add_argument("--out", help="folder for summary.json, equity.csv, trades.csv")
        p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        return a.fn(a)
    except Problem as e:
        print("backtest.py: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
