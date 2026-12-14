"""Offline, frozen reference experiment; never fetches data or changes Paper Lab.

At a completed regular close: buy if ROC20 > 0%, close > SMA20, and the
contemporaneous SPY close > its SMA20. Enter at the NEXT supplied session open,
exit three session intervals later at the open, with 5 bps slippage per side,
zero commissions, exactly one share, and no overlapping positions. This is a
simple comparison baseline, not a proposed deployment or established edge.

Input must contain a complete, consistently adjusted daily regular-session
series with synchronized benchmark_close values. Missing sessions, historical
constituent membership, corporate actions, spreads and liquidity are the data
supplier's responsibility. This experiment alone cannot validate execution.
"""

import argparse
from datetime import date, datetime, time, timezone
import importlib
from math import isclose, isfinite
from statistics import fmean
import json
import sys

from .quant import EASTERN, _number, _smooth, _time


STRATEGY_VERSION = "frozen-momentum20-spy-sma20-open3-v1"
ENGINES = ("reference", "vectorbt", "pandas-ta", "all")


def _history(history, as_of):
    cutoff = _time(as_of)
    rows = []
    for source in history:
        stamp = source.get("timestamp")
        if stamp is None:
            stamp = datetime.combine(date.fromisoformat(source["date"]), time(16), EASTERN)
        completed = _time(stamp)
        if completed > cutoff:
            continue
        day = completed.astimezone(EASTERN).date()
        if completed < datetime.combine(day, time(16), EASTERN):
            raise ValueError("Daily bars must be labeled no earlier than 16:00 ET.")
        if source.get("interpolated"):
            raise ValueError("Interpolated bars cannot be used for this experiment.")
        row = {key: _number(source[key]) for key in
               ("open", "high", "low", "close", "volume", "benchmark_close")}
        if (min(row[key] for key in ("open", "low", "close", "benchmark_close")) <= 0
                or row["volume"] < 0 or row["low"] > min(row["open"], row["close"])
                or row["high"] < max(row["open"], row["close"])):
            raise ValueError("Expected positive prices and valid OHLCV ranges.")
        row.update(date=day.isoformat(), completed=completed,
                   opened=datetime.combine(day, time(9, 30), EASTERN).astimezone(timezone.utc))
        rows.append(row)
    rows.sort(key=lambda row: row["completed"])
    if len({row["date"] for row in rows}) != len(rows):
        raise ValueError("Duplicate session dates are not allowed.")
    return rows


def _indicators(rows):
    close = [row["close"] for row in rows]
    benchmark = [row["benchmark_close"] for row in rows]
    return [{"sma20": fmean(close[i-19:i+1]) if i >= 19 else None,
             "roc20_pct": (close[i] / close[i-20] - 1) * 100 if i >= 20 else None,
             "benchmark_sma20": fmean(benchmark[i-19:i+1]) if i >= 19 else None}
            for i in range(len(rows))]


def _reference(rows, indicators, slippage):
    trades, i = [], 20
    while i + 4 < len(rows):
        row, signal = rows[i], indicators[i]
        if (signal["roc20_pct"] <= 0 or row["close"] <= signal["sma20"]
                or row["benchmark_close"] <= signal["benchmark_sma20"]):
            i += 1
            continue
        entry, exit_ = i + 1, i + 4
        entry_price = rows[entry]["open"] * (1 + slippage)
        exit_price = rows[exit_]["open"] * (1 - slippage)
        trades.append({"signal_index": i, "entry_index": entry, "exit_index": exit_,
                       "features_as_of": row["completed"].isoformat(),
                       "prediction_at": row["completed"].isoformat(),
                       "entry_at": rows[entry]["opened"].isoformat(),
                       "outcome_at": rows[exit_]["opened"].isoformat(),
                       "label_available_at": rows[exit_]["completed"].isoformat(),
                       "entry_price": entry_price, "exit_price": exit_price,
                       "net_pnl": exit_price-entry_price,
                       "net_return": exit_price/entry_price-1})
        i = exit_  # A new signal may be evaluated at this session's later close.
    return {"status": "ok", "trade_count": len(trades), "trades": trades,
            "net_pnl_one_share": sum(trade["net_pnl"] for trade in trades),
            "mean_trade_net_return": fmean(t["net_return"] for t in trades) if trades else None}


def _vectorbt(rows, reference, slippage):
    vbt, pd = importlib.import_module("vectorbt"), importlib.import_module("pandas")
    if not rows:
        return {"status": "insufficient_data", "trade_count": 0}
    index = pd.DatetimeIndex([row["opened"] for row in rows])
    opens = pd.Series([row["open"] for row in rows], index=index)
    # VectorBT's documented no-order sentinel is NaN. A zero-sized long-only
    # order may be rejected while flat, hiding the actual accounting checks.
    sizes = pd.Series(float("nan"), index=index)
    for trade in reference["trades"]:
        sizes.iloc[trade["entry_index"]] = 1.
        sizes.iloc[trade["exit_index"]] = -1.
    portfolio = vbt.Portfolio.from_orders(
        opens, size=sizes, price=opens, size_type="amount", direction="longonly",
        fees=0., fixed_fees=0., slippage=slippage, allow_partial=False,
        raise_reject=True, init_cash=max(opens)*(len(rows)+2), freq="1D")
    actual = portfolio.trades.closed.records_arr
    if len(actual) != reference["trade_count"]:
        raise AssertionError("vectorbt closed-trade count differs from reference.")
    for expected, observed in zip(reference["trades"], actual):
        for field, target in (("entry_idx", "entry_index"), ("exit_idx", "exit_index")):
            if int(observed[field]) != expected[target]:
                raise AssertionError("vectorbt execution chronology differs from reference.")
        for field, target in (("entry_price", "entry_price"), ("exit_price", "exit_price"),
                              ("pnl", "net_pnl"), ("return", "net_return")):
            if not isclose(float(observed[field]), expected[target], rel_tol=1e-10, abs_tol=1e-10):
                raise AssertionError(f"vectorbt {field} differs from independent cost oracle.")
    if not isclose(float(portfolio.total_profit()), reference["net_pnl_one_share"], abs_tol=1e-8):
        raise AssertionError("vectorbt aggregate P&L differs from reference.")
    return {"status": "matched", "version": getattr(vbt, "__version__", "unknown"),
            "trade_count": len(actual), "net_pnl_one_share": float(portfolio.total_profit()),
            "oracle_checks": ["chronology", "closed_trades", "entry_exit_slippage", "net_returns", "net_pnl"]}


def _pandas_ta(rows, indicators):
    ta, pd = importlib.import_module("pandas_ta_classic"), importlib.import_module("pandas")
    if len(rows) < 21:
        return {"status": "insufficient_data", "samples": 0}
    close = pd.Series([row["close"] for row in rows])
    values = {"sma20": ta.sma(close, length=20, talib=False),
              "roc20_pct": ta.roc(close, length=20, talib=False)}
    errors = {}
    for key, series in values.items():
        pairs = [(i, expected[key]) for i, expected in enumerate(indicators) if expected[key] is not None]
        errors[key] = max(abs(float(series.iloc[i])-expected) for i, expected in pairs)
        if any(not isclose(float(series.iloc[i]), expected, rel_tol=1e-10, abs_tol=1e-10)
               for i, expected in pairs):
            raise AssertionError(f"pandas-ta-classic {key} differs from reference.")
    changes = [rows[i]["close"]-rows[i-1]["close"] for i in range(1, len(rows))]
    gains = _smooth([max(0, change) for change in changes], 14, 1/14)
    losses = _smooth([max(0, -change) for change in changes], 14, 1/14)
    native_rsi = [None]*14 + [100*g/(g+l) if g+l else 50 for g, l in zip(gains, losses)]
    ta_rsi = ta.rsi(close, length=14, talib=False)
    rsi_pairs = [(native_rsi[i], float(ta_rsi.iloc[i])) for i in range(14, len(rows))
                 if isfinite(float(ta_rsi.iloc[i]))]
    return {"status": "matched", "version": getattr(ta, "__version__", "unknown"),
            "samples": len(rows)-20, "max_absolute_error": errors,
            "rsi_comparison": {"parity_required": False, "finite_pairs": len(rsi_pairs),
                               "max_absolute_difference": max((abs(a-b) for a, b in rsi_pairs), default=None),
                               "native_latest": native_rsi[-1],
                               "pandas_ta_latest": float(ta_rsi.iloc[-1]) if isfinite(float(ta_rsi.iloc[-1])) else None},
            "rsi_note": "Independent implementations: seeding and zero-movement conventions may differ by release; no strategy change."}


def benchmark(history, *, as_of, engine="reference", slippage_bps=5):
    """Return a JSON-safe offline experiment; optional engines are imported on demand."""
    if engine not in ENGINES:
        raise ValueError(f"engine must be one of {ENGINES}")
    slippage = _number(slippage_bps)/10000
    if not 0 <= slippage < 1:
        raise ValueError("slippage_bps must be between 0 and 10000 (exclusive).")
    rows = _history(history, as_of)
    indicators = _indicators(rows)
    reference = _reference(rows, indicators, slippage)
    results = {"reference": reference}
    for name, callback in (("vectorbt", lambda: _vectorbt(rows, reference, slippage)),
                           ("pandas-ta", lambda: _pandas_ta(rows, indicators))):
        if engine in (name, "all"):
            try:
                results[name] = callback()
            except ModuleNotFoundError as exc:
                results[name] = {"status": "unavailable", "missing_module": exc.name,
                                 "reason": "Install requirements-research.txt in an isolated research environment."}
            except ImportError as exc:
                results[name] = {"status": "unavailable", "error_type": "ImportError",
                                 "reason": str(exc)}
    return {"strategy_version": STRATEGY_VERSION, "as_of": _time(as_of).isoformat(),
            "bar_count": len(rows), "slippage_bps_per_side": slippage_bps,
            "fees_per_side": 0, "holding_session_intervals": 3,
            "sizing": "one share; sequential trades; not a $30,000 portfolio simulation",
            "signal_rule": "ROC20 > 0%; close > SMA20; SPY close > SPY SMA20; next-session open",
            "latest_indicators": indicators[-1] if indicators else None,
            "results": results,
            "limits": ["Supplied sessions must be complete and synchronized, with consistent adjustment.",
                       "No live execution, strategy promotion, fetching, or ledger writes.",
                       "Historical universe membership and wider spreads require separate validation."]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=ENGINES, default="reference")
    parser.add_argument("--as-of", required=True, help="Timezone-aware ISO timestamp")
    args = parser.parse_args(argv)
    try:
        payload = json.load(sys.stdin)
        result = benchmark(payload["history"], as_of=args.as_of, engine=args.engine)
    except (ValueError, TypeError, KeyError) as exc:
        parser.exit(2, f"Invalid offline benchmark input: {exc}\n")
    print(json.dumps(result, indent=2, allow_nan=False))
    return 0 if all(r["status"] != "unavailable" for r in result["results"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
