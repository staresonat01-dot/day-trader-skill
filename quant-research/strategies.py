"""Trading rules for backtest.py. Each rule is one small function.

A rule takes the daily bars of ONE stock and returns one signal per bar:

    1     be in the stock
    0     be in cash
    None  not enough history yet

bars is a dict of equal-length lists: date, open, high, low, close, volume.
Prices are adjusted for splits and dividends. The signal for bar i may use
bars 0..i only. backtest.py trades it at the open of bar i + 1, and stops with
an error if a rule looks into the future.

To add a rule: write the function, then add it to STRATEGIES at the bottom.
Its keyword arguments become --param name=value.
"""


def sma(values, n):
    """Simple moving average; None until there are n values."""
    out, total = [], 0.0
    for i, v in enumerate(values):
        total += v
        if i >= n:
            total -= values[i - n]
        out.append(total / n if i >= n - 1 else None)
    return out


def sma_trend(bars, fast=50, slow=200):
    """In the stock while its fast moving average is above its slow one."""
    if not (isinstance(fast, int) and isinstance(slow, int) and 0 < fast < slow):
        raise ValueError("sma_trend needs whole numbers with 0 < fast < slow")
    f, s = sma(bars["close"], fast), sma(bars["close"], slow)
    return [None if b is None else int(a > b) for a, b in zip(f, s)]


STRATEGIES = {"sma_trend": sma_trend}
