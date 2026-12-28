# QuantResearch: the daily backtester

Tests one trading rule on many stocks over many years, after costs, against
simply holding SPY. Plain Python 3.8+, nothing to install. It reads prices and
does arithmetic; it cannot place an order.

```bash
cd quant-research
python3 backtest.py fetch AAPL MSFT KO JPM XOM       # daily history since 2005, plus SPY
python3 backtest.py run AAPL MSFT KO JPM XOM         # the 50/200-day trend rule
python3 backtest.py run AAPL MSFT KO JPM XOM --param fast=20 --param slow=100 --out results
```

On Windows, type `py` instead of `python3`.

`--out` writes `summary.json`, `equity.csv` (account value by day) and
`trades.csv`. Prices are saved in `data/`; run `fetch` again to refresh them.
You can also put your own `TICKER.csv` there with the columns
`date,open,high,low,close,volume`, already adjusted for splits and dividends.

## The honest-test workflow

1. `run` shows only the first 70% of the period. The rest is held back.
   Try ideas here.
2. When the rule is final, add `--holdout-test` once. That is the number to
   believe. If you then change the rule, the holdout is used up.

Refreshing prices or changing tickers can move the 70% line. Pin it with
`--split 2020-01-01`.

## How it trades

- The signal comes from a day's close; the trade happens at the **next** open.
- Each stock gets an equal slot of the account when bought, then runs until the
  rule says sell. Long only, no borrowing. Fractional shares. Idle cash earns 0.
- Every buy and sell pays 1 bp in fees and 5 bps in slippage (1 bp = 0.01%).
  Change them with `--fee-bps` and `--slippage-bps`.
- The test starts once the rule has enough history, and both comparisons cover
  the same days. "Hold same" buys the same stocks and never sells.
- Win rate and trade count cover finished trades. Open positions are in the
  account value at the last close.
- The Sharpe ratio uses daily returns, 252 days a year and a 0% risk-free rate.

## Add your own rule

Write a function in `strategies.py` and add it to `STRATEGIES`:

```python
def dip(bars, days=5):
    """In while the close is below its close `days` bars ago."""
    c = bars["close"]
    return [None if i < days else int(c[i] < c[i - days]) for i in range(len(c))]
```

Then `--strategy dip --param days=3`. The backtester re-runs each rule with
later bars hidden and stops if any earlier signal changes. That catches most
accidental peeking, not every possible kind.

## What it cannot tell you

- **You picked the stocks today.** Testing today's winners flatters any rule
  (survivorship bias). Compare with "Hold same", not only with SPY.
- **Trying many settings finds lucky ones.** That is what the holdout is for.
- Taxes, and interest on cash, are not included.
- Yahoo's data is free and unofficial, and can have errors.

A good backtest does not guarantee future profits. Not financial advice.
