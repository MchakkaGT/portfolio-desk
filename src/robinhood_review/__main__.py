"""Run a read-only query using Codex's existing Robinhood connection."""

import argparse
import json
import sqlite3
import sys
from decimal import Decimal

from .analytics import portfolio_snapshot, realized_summary
from .codex_mcp import CodexMcp, CodexMcpError
from .history import compare_snapshots, list_snapshots, save_snapshot


def pages(client, tool, params, rows_key, cursor_key):
    rows = []
    seen = set()
    while True:
        page = client.call(tool, params)
        rows.extend(row for row in page.get(rows_key) or [] if row is not None)
        cursor = page.get(cursor_key)
        if not cursor:
            return rows
        if cursor in seen:
            raise CodexMcpError(f"{tool} returned a repeated pagination cursor.")
        seen.add(cursor)
        params = {**params, "cursor": cursor}


def account_for(client, last_four):
    accounts = client.call("get_accounts", {}).get("accounts") or []
    candidates = [
        a for a in accounts if a and a.get("state") == "active"
        and a.get("brokerage_account_type") == "individual"
        and not a.get("agentic_allowed")
        and (a["account_number"].endswith(last_four) if last_four else a.get("is_default"))
    ]
    if len(candidates) != 1:
        raise CodexMcpError("Could not select one active individual brokerage account. Specify its last four characters with --account.")
    return candidates[0]


def get_snapshot(client, account):
    params = {"account_number": account["account_number"]}
    portfolio = client.call("get_portfolio", params)
    positions = pages(client, "get_equity_positions", params, "positions", "next")
    symbols = sorted({row["symbol"] for row in positions if row.get("symbol") and row.get("type") != "empty"})
    quotes = []
    quote_errors = []
    for start in range(0, len(symbols), 20):
        batch = symbols[start:start + 20]
        try:
            quotes.extend(client.call("get_equity_quotes", {"symbols": batch}).get("results") or [])
        except CodexMcpError:
            quote_errors.extend(batch)
    snapshot = portfolio_snapshot(positions, quotes, portfolio)
    if quote_errors:
        snapshot["failed_quote_requests"] = quote_errors
    return snapshot


def get_realized(client, account, span):
    params = {"account_number": account["rhs_account_number"], "span": span}
    breakdown = {"all": client.call("get_realized_pnl", params)}
    unavailable = []
    for asset in ("equity", "option", "crypto"):
        try:
            breakdown[asset] = client.call("get_realized_pnl", {**params, "asset_classes": [asset]})
        except CodexMcpError:
            unavailable.append(asset)
    result = realized_summary(breakdown)
    if unavailable:
        result["unavailable_asset_classes"] = unavailable
    return result


def get_stock(client, symbol):
    tools = {
        "quote": ("get_equity_quotes", {"symbols": [symbol]}),
        "fundamentals": ("get_equity_fundamentals", {"symbols": [symbol]}),
        "earnings": ("get_earnings_results", {"symbol": symbol}),
        "analyst_ratings": ("get_equity_analyst_ratings", {"symbols": [symbol]}),
    }
    result = {"symbol": symbol}
    unavailable = []
    for label, (tool, args) in tools.items():
        try:
            result[label] = client.call(tool, args)
        except CodexMcpError:
            unavailable.append(label)
    if len(unavailable) == len(tools):
        raise CodexMcpError("Robinhood did not return stock research data. Check the symbol and connection.")
    if unavailable:
        result["unavailable_sections"] = unavailable
    return result


def reconcile_history(client, account):
    params = {"account_number": account["rhs_account_number"], "span": "all"}
    aggregate = client.call("get_realized_pnl", params)
    trades = pages(client, "get_pnl_trade_history", params, "trades", "next_cursor")
    named = [trade for trade in trades if trade.get("symbol", "").strip()]
    unnamed = [trade for trade in trades if not trade.get("symbol", "").strip()]

    def total(rows):
        return sum((Decimal(row["realized_gain"]) for row in rows), Decimal(0))

    reported = Decimal(aggregate["total_returns"])
    named_total = total(named)
    return {
        "window": "all",
        "aggregate_realized_pnl": str(reported),
        "trade_history_realized_pnl": str(named_total + total(unnamed)),
        "named_trade_count": len(named),
        "named_trade_pnl": str(named_total),
        "unnamed_trade_count": len(unnamed),
        "unnamed_trade_pnl": str(total(unnamed)),
        "named_trades_minus_aggregate": str(named_total - reported),
        "note": "The trade history does not label asset class. An unnamed trade is not proof of an event contract. Reconcile with statements, fees, and cash flows before drawing conclusions about the account's lifetime return.",
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account", metavar="LAST4", help="Use an individual brokerage account by its last four characters. Defaults to the primary account.")
    sub = parser.add_subparsers(dest="command", required=True)
    portfolio = sub.add_parser("portfolio", help="Account value, position weights, and open stock and ETF P&L.")
    portfolio.add_argument("--save", action="store_true", help="Record this snapshot in local portfolio history.")
    sub.add_parser("history", help="List locally saved portfolio snapshots.")
    sub.add_parser("capture", help="Save a portfolio snapshot JSON object from stdin.")
    compare = sub.add_parser("compare", help="Compare two saved snapshots by ID.")
    compare.add_argument("before", type=int)
    compare.add_argument("after", type=int)
    realized = sub.add_parser("realized", help="Closed-trade P&L by asset class and reporting period.")
    realized.add_argument("--span", choices=("day", "week", "month", "3month", "ytd", "year", "all"), default="ytd")
    sub.add_parser("reconcile", help="Compare all-time trade history with the broker's aggregate P&L.")
    trades = sub.add_parser("trades", help="Closed-trade P&L with execution details.")
    trades.add_argument("--span", choices=("week", "month", "3month", "ytd", "all"), default="week")
    trades.add_argument("--symbol", help="Filter to one ticker.")
    stock = sub.add_parser("stock", help="Quote, fundamentals, earnings, and analyst consensus.")
    stock.add_argument("symbol")
    args = parser.parse_args(argv)
    if args.account and (len(args.account) != 4 or not args.account.isascii() or not args.account.isalnum()):
        parser.error("--account takes the last four characters of the account number")

    try:
        if args.command == "capture":
            snapshot = json.load(sys.stdin)
            if not isinstance(snapshot, dict) or not isinstance(snapshot.get("equities"), dict) or not isinstance(snapshot["equities"].get("positions"), list):
                raise ValueError("Expected a normalized portfolio JSON snapshot with an equities.positions list.")
            saved = save_snapshot(snapshot)
            result = {"id": saved["id"], "captured_at": saved["captured_at"]}
        elif args.command in {"history", "compare"}:
            records = list_snapshots(account_last4=args.account)
            if args.command == "history":
                result = [{
                    "id": row["id"],
                    "captured_at": row["captured_at"],
                    "account_last4": row["account_last4"],
                    "account_value": row["snapshot"].get("account_value"),
                    "equity_close_date": row["snapshot"].get("equities", {}).get("close_date"),
                } for row in records]
            else:
                by_id = {row["id"]: row for row in records}
                if args.before not in by_id or args.after not in by_id:
                    raise ValueError("Both IDs must be present in local portfolio history.")
                result = compare_snapshots(by_id[args.before], by_id[args.after])
        else:
            result = run_live(args)
    except (CodexMcpError, ValueError, OSError, sqlite3.Error) as exc:
        print(f"Robinhood research: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


def run_live(args):
    with CodexMcp() as client:
        if args.command == "stock":
            return get_stock(client, args.symbol.strip().upper())
        account = account_for(client, args.account)
        if args.command == "portfolio":
            result = get_snapshot(client, account)
        elif args.command == "realized":
            result = get_realized(client, account, args.span)
        elif args.command == "reconcile":
            result = reconcile_history(client, account)
        else:
            params = {"account_number": account["rhs_account_number"], "span": args.span}
            if args.symbol:
                params["symbol"] = args.symbol.strip().upper()
            result = {
                "window": args.span,
                "trades": pages(client, "get_pnl_trade_history", params, "trades", "next_cursor"),
            }
        result["account_last4"] = account["account_number"][-4:]
        if args.command == "portfolio" and args.save:
            saved = save_snapshot(result)
            result["saved_snapshot"] = {"id": saved["id"], "captured_at": saved["captured_at"]}
        return result


if __name__ == "__main__":
    raise SystemExit(main())
