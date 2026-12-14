"""Run a scheduled fill smoke test against an isolated paper ledger."""

import argparse
import json
import sys
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from robinhood_review.codex_mcp import CodexMcp, CodexMcpError
from robinhood_review.paper import PaperBook
from robinhood_review.practice import benchmark_quote, enter


SESSION = datetime.fromisoformat("2026-11-13T10:30:00-05:00")
SYMBOL = "XYZ"


class FixtureBroker:
    def call(self, tool, arguments):
        symbol = arguments["symbols"][0]
        ts = (SESSION - timedelta(seconds=10)).isoformat()
        if tool == "get_equity_price_book" and symbol == SYMBOL:
            return {"books": [{"symbol": symbol, "updated_at": ts,
                               "bids": [{"price": "99.90", "quantity": "20"}],
                               "asks": [{"price": "100.10", "quantity": "20"}]}]}
        if tool == "get_equity_quotes" and symbol == "SPY":
            return {"results": [{"quote": {"symbol": symbol, "state": "active", "venue_bid_time": ts,
                                          "venue_ask_time": ts, "bid_price": "599.90", "ask_price": "600.10"}}]}
        raise AssertionError("Unexpected quote fixture request.")


def verify_fill(path):
    book = PaperBook(path, clock=lambda: SESSION)
    book.configure("30000")
    pred = book.predict({
        "opportunity_key": "fixture:scheduled-fill", "symbol": SYMBOL,
        "strategy": "Scheduled fill fixture", "direction": "up", "horizon_days": 1,
        "thesis": "Synthetic test input", "exit_plan": "Timed test exit",
        "instrument": {"kind": "stock", "symbol": SYMBOL}, "max_loss_usd": "500",
        "exit_after": (SESSION + timedelta(hours=1)).isoformat(),
        "evidence": {"as_of": SESSION.isoformat(), "fixture": True},
    })
    request = {"prediction_id": pred["id"], "candidate": {
        "quantity": 1, "fee_per_unit": "0.02", "slippage_bps": 5,
        "max_loss": 500, "max_concentration_pct": 2, "scenario_source": "Synthetic fixture",
        "scenarios": [{"move_pct": -4, "weight": .25}, {"move_pct": 4, "weight": .75}],
    }}
    technical = {"last_bar_at": (SESSION - timedelta(days=1)).isoformat(),
                 "signals": {"rsi_vs_50": "bullish", "close_vs_sma20": "bullish"}}
    with patch("robinhood_review.practice.datetime", wraps=datetime) as clock, \
            patch("robinhood_review.practice.stock_analysis", return_value={"technicals": technical}):
        clock.now.side_effect = lambda zone=None: SESSION.astimezone(zone)
        kwargs = {"mcp_factory": lambda: nullcontext(FixtureBroker()), "idempotent": True}
        result = enter(book, request, **kwargs)
        if not result["validation"]["can_paper_trade"] or not result["fill"]:
            raise ValueError("The guarded entry did not commit a simulated fill.")
        first = result["fill"]
        second = enter(PaperBook(path, clock=lambda: SESSION), request, **kwargs)["fill"]
    state = PaperBook(path, clock=lambda: SESSION).summary()
    if first["id"] != second["id"] or len(state["open_positions"]) != 1 or len(state["predictions"]) != 1:
        raise ValueError("The reopened ledger did not contain exactly one prediction and fill.")
    if state["cash"] == state["initial_cash"]:
        raise ValueError("The fill did not debit virtual cash.")
    return {"fill_id": first["id"], "prediction_id": pred["id"], "idempotent": True,
            "open_positions": len(state["open_positions"]), "cash_debited": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--codex", required=True)
    args = parser.parse_args()
    args.output_dir.mkdir(mode=0o700, exist_ok=False)
    result = {"started_at": datetime.now(timezone.utc).isoformat(), "market_data": "synthetic fill fixture"}
    try:
        result["fill"] = verify_fill(args.output_dir / "fixture-paper.sqlite3")
        with CodexMcp(args.codex, timeout=15, disabled_stdio_servers=("portfolio-desk-paper",)) as client:
            result["live_read_only_quote_as_of"] = benchmark_quote(client)["as_of"]
        result["status"] = "passed"
    except (AssertionError, CodexMcpError, OSError, ValueError) as exc:
        result.update(status="failed", error=str(exc))
    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    temporary = args.output_dir / "result.tmp"
    temporary.write_text(json.dumps(result, indent=2), encoding="utf-8")
    temporary.replace(args.output_dir / "result.json")
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
