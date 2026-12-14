"""Verify Portfolio Desk without adding anything to its real or paper records."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import tomllib
from zoneinfo import ZoneInfo

from run_module import ROOT, project_environment

sys.path.insert(0, str(ROOT / "src"))

from robinhood_review.__main__ import account_for, pages
from robinhood_review.codex_mcp import CodexMcp, CodexMcpError, READ_TOOLS, SERVER, SERVER_URL, codex_executable
from robinhood_review.dashboard import DashboardData, DashboardServer
from robinhood_review.paper import DEFAULT_PAPER_PATH, PaperBook


def require(condition, message):
    if not condition:
        raise ValueError(message)


def verify_tools(check_cli=True):
    ZoneInfo("America/New_York")
    with (ROOT / ".codex/config.toml").open("rb") as file:
        config = tomllib.load(file)["mcp_servers"][SERVER]
    allowed = set(config["enabled_tools"])
    require(config["url"] == SERVER_URL and allowed == READ_TOOLS, "Research allowlists do not match.")
    require(all(tool.startswith("get_") or tool == "search" for tool in allowed),
            "A tool outside the read-only naming policy is present.")
    verify_denied_order()
    if check_cli:
        path = codex_executable()
        for args in (["--version"], ["app-server", "--help"]):
            result = subprocess.run([path, *args], capture_output=True, text=True, timeout=20)
            require(result.returncode == 0, "Codex CLI or app-server failed to start.")


def verify_denied_order():
    """Reject denied tools before Codex starts or any network is used."""
    try:
        CodexMcp().call("place_order")
    except CodexMcpError as exc:
        require("outside" in str(exc), "Order call did not fail at the read-only gate.")
    else:
        raise ValueError("Order call passed the read-only gate.")


def verify_paper(path):
    # A fixed regular-session clock makes the test independent of the time of day.
    now = datetime(2026, 11, 12, 15, 0, tzinfo=timezone.utc)
    book = PaperBook(path, clock=lambda: now)
    book.configure("30000")
    prediction = book.predict({
        "symbol": "XYZ", "strategy": "migration health fixture", "direction": "up",
        "horizon_days": 1, "thesis": "Synthetic fixture", "exit_plan": "Synthetic timed close",
        "instrument": {"kind": "stock", "symbol": "XYZ"},
        "evidence": {"fixture": True, "as_of": now.isoformat()},
    })
    quote = {"bid": "9", "ask": "10", "instrument_id": "XYZ", "as_of": now.isoformat(),
             "source": "synthetic migration health fixture", "bid_size": 10, "ask_size": 10}
    entry = book.open(prediction["id"], quote, 2, fee="1")
    try:
        book.open(prediction["id"], quote, 2)
    except ValueError as exc:
        require("already" in str(exc), "Duplicate paper entry did not fail for the expected reason.")
    else:
        raise ValueError("Duplicate paper entry was accepted.")
    now += timedelta(minutes=1)
    reopened = PaperBook(path, clock=lambda: now)
    require(reopened.summary()["buying_power"] == "29979.00", "Paper cash did not survive reopen.")
    reopened.close(entry["id"], {**quote, "as_of": now.isoformat(), "bid": "11", "ask": "12"}, fee="1")
    summary = PaperBook(path, clock=lambda: now).summary()
    require(summary["initial_cash"] == "30000.00" and summary["equity"] == "30000.00"
            and summary["closed_trades"] == 1, "Synthetic paper ledger did not reconcile.")


def verify_http(root):
    book = PaperBook(root / "paper.sqlite3")
    data = DashboardData(history_path=root / "history.sqlite3", journal_path=root / "journal.sqlite3",
                         trade_path=root / "trades.json", research_reader=lambda: [], paper_reader=book.summary)
    with DashboardServer(0, data=data) as server:
        host, port = server.server_address
        require(host == "127.0.0.1", "Dashboard is not restricted to loopback.")
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        conn = HTTPConnection(host, port, timeout=5)
        try:
            conn.request("GET", "/")
            response = conn.getresponse()
            require(response.status == 200 and b"Portfolio Desk" in response.read(),
                    "Dashboard HTML did not load.")
            conn.request("GET", "/api/dashboard")
            response = conn.getresponse()
            require(response.status == 200, "Dashboard API failed.")
            payload = json.loads(response.read())
            require(payload["paper"]["initial_cash"] == "30000.00" and payload["paper"]["closed_trades"] == 1,
                    "Dashboard did not expose the isolated paper fixture.")
            conn.request("GET", "/api/dashboard", headers={"Host": f"example.invalid:{port}"})
            response = conn.getresponse()
            require(response.status == 403, "Dashboard accepted a nonlocal host.")
            response.read()
        finally:
            conn.close()
            server.shutdown()
            worker.join(timeout=5)


def verify_live():
    with CodexMcp() as client:
        account = account_for(client, None)
        args = {"account_number": account["account_number"]}
        require(bool(client.call("get_portfolio", args)), "Portfolio response was empty.")
        pages(client, "get_equity_positions", args, "positions", "next")
        require(bool(client.call("get_equity_quotes", {"symbols": ["SPY"]}).get("results")),
                "Read-only equity quote response was empty.")


def verify_restored(expected_cash):
    book_path = DEFAULT_PAPER_PATH
    require(book_path.is_file(), "The migrated paper ledger is missing.")
    for path in sorted(book_path.parent.glob("*.sqlite3")):
        if path.is_file():
            with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
                require(connection.execute("PRAGMA quick_check").fetchall() == [("ok",)],
                        f"Integrity check failed for {path.name}.")
    summary = PaperBook(book_path).summary()
    require(summary["initial_cash"] == expected_cash, "Migrated starting balance differs from the expected value.")
    print("Restored SQLite integrity and Paper Lab starting balance verified.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tests", action="store_true", help="Also run all repository unit tests.")
    parser.add_argument("--live", action="store_true", help="After OAuth, verify read-only broker calls in memory.")
    parser.add_argument("--restored", action="store_true", help="Check restored local records read-only.")
    parser.add_argument("--initial-cash", default="30000.00", help="Expected paper starting balance for --restored.")
    parser.add_argument("--skip-codex-cli", action="store_true", help="Run offline checks without an installed CLI.")
    args = parser.parse_args()
    if args.live and args.skip_codex_cli:
        parser.error("--live requires the Codex CLI.")
    try:
        verify_tools(not args.skip_codex_cli)
        print("Time zone and read-only tool guard verified.")
        with TemporaryDirectory(prefix="portfolio-desk-health-") as directory:
            root = Path(directory)
            verify_paper(root / "paper.sqlite3")
            verify_http(root)
        print("Loopback dashboard and isolated paper open/close/restart/duplicate checks passed.")
        if args.tests:
            subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], check=True,
                           cwd=ROOT, env=project_environment())
        if args.restored:
            verify_restored(args.initial_cash)
        if args.live:
            verify_live()
            print("Read-only Robinhood portfolio, equity positions, and SPY quote verified.")
    except (CodexMcpError, KeyError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        parser.exit(1, f"Health check failed: {exc}\n")


if __name__ == "__main__":
    main()
