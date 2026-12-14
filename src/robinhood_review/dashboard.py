"""Serve a private portfolio and research dashboard on this computer."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from threading import Lock

from . import journal
from .__main__ import account_for, get_snapshot, pages
from .codex_mcp import CodexMcp, CodexMcpError
from .data_paths import PRIVATE_DIR
from .history import DEFAULT_HISTORY_PATH, _selected_snapshot, list_snapshots, save_snapshot
from .paper import PaperBook
from .paper_decisions import DECISIONS_PATH, DecisionJournal
from .intraday_store import IntradayStore
from .overnight import latest_checkpoint
from .evaluation import paper_evidence
from .practice import analyze, discover
from .research import DEFAULT_RESEARCH_PATH, dashboard_ready, list_research, list_research_preferences, set_research_preference


UI_DIRECTORY = Path(__file__).with_name("dashboard_ui")
TRADE_CACHE = PRIVATE_DIR / "dashboard_trades.json"
CASH_CACHE = PRIVATE_DIR / "dashboard_cash.json"
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}


def _cached_trades(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _save_trades(path, report):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        pending = Path(file.name)
        try:
            json.dump(report, file, allow_nan=False)
            file.close()
            os.replace(pending, path)
        finally:
            pending.unlink(missing_ok=True)


def _trade_report(client, account):
    rows = pages(client, "get_pnl_trade_history", {
        "account_number": account["rhs_account_number"], "span": "month",
    }, "trades", "next_cursor")
    fields = ("symbol", "timestamp", "side", "quantity", "price", "realized_gain")
    entries = [{field: trade.get(field) for field in fields} for trade in rows]
    known_amounts = []
    for entry in entries:
        try:
            amount = Decimal(entry["realized_gain"])
        except (TypeError, InvalidOperation):
            continue
        if amount.is_finite():
            known_amounts.append(amount)
    return {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "window": "month",
        "entries": entries,
        "net_pnl": format(sum(known_amounts, Decimal(0)), ".2f")
        if len(known_amounts) == len(entries) else None,
        "closing_trade_count": len(entries),
        "available": True,
    }


def _cash_report(client, account, snapshot):
    cash, power = snapshot.get("cash"), snapshot.get("buying_power")
    if cash is None or power is None:
        return None
    gap = Decimal(cash) - Decimal(power)
    orders = []
    for state in ("new", "queued", "confirmed", "unconfirmed", "partially_filled"):
        for order in pages(client, "get_equity_orders", {
            "account_number": account["account_number"], "state": state,
        }, "orders", "next"):
            if order.get("side") != "buy" or order.get("type") != "limit" or order.get("trigger") != "immediate":
                continue
            try:
                quantity = Decimal(order["quantity"]) - Decimal(order["cumulative_quantity"])
                limit = Decimal(order["price"])
                if quantity > 0 and limit > 0:
                    orders.append({"symbol": order["symbol"], "shares": format(quantity.normalize(), "f"),
                                   "limit": str(limit), "amount": format(quantity * limit, ".2f")})
            except (KeyError, TypeError, InvalidOperation):
                continue
    return {"cash": cash, "buying_power": power, "difference": format(gap, ".2f"),
            "open_buy_limits": orders,
            "matches_gap": gap > 0 and sum((Decimal(row["amount"]) for row in orders), Decimal(0)) == gap}


def _field(data, name, validate, *, required=False):
    value = data.get(name)
    if value in (None, "") and not required:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name.replace('_', ' ').capitalize()} is required as text.")
    try:
        return validate(value)
    except argparse.ArgumentTypeError as exc:
        raise ValueError(f"{name.replace('_', ' ').capitalize()}: {exc}.") from None


def _choice(value, options):
    if value not in options:
        raise argparse.ArgumentTypeError(f"choose {', '.join(options)}")
    return value


class DashboardData:
    def __init__(self, *, history_path=DEFAULT_HISTORY_PATH, journal_path=journal.DEFAULT_DB,
                 trade_path=TRADE_CACHE, cash_path=None, research_reader=None, mcp=CodexMcp,
                 paper_reader=None, research_path=None, paper_decisions_path=None):
        self.history_path = history_path
        self.journal_path = journal_path
        self.trade_path = trade_path
        self.cash_path = cash_path if cash_path is not None else trade_path.with_name(CASH_CACHE.name)
        self.research_path = research_path if research_reader is not None else (research_path or DEFAULT_RESEARCH_PATH)
        self.research_reader = research_reader or (lambda: list_research(path=self.research_path))
        self.paper_reader = paper_reader or PaperBook().summary
        path = paper_decisions_path if paper_decisions_path is not None else Path(history_path).with_name(DECISIONS_PATH.name)
        self.paper_decisions = DecisionJournal(path)
        self.intraday = IntradayStore(Path(history_path).with_name("intraday.sqlite3"))
        self.mcp = mcp
        self.refresh_lock = Lock()

    def read(self):
        today = journal._now().date().isoformat()
        decisions = []
        if self.journal_path.is_file():
            with closing(journal._connect(self.journal_path, write=False)) as connection:
                connection.execute("BEGIN")
                decisions = journal._entries(connection, today)
        paper = self.paper_reader()
        return {
            "snapshots": list_snapshots(path=self.history_path),
            "decisions": list(reversed(decisions)),
            "scorecard": journal._scorecard(decisions, today),
            "research": [brief for brief in self.research_reader() if dashboard_ready(brief)],
            "research_preferences": list_research_preferences(path=self.research_path) if self.research_path else {},
            "trades": _cached_trades(self.trade_path),
            "cash_detail": _cached_trades(self.cash_path),
            "paper": paper,
            "paper_evidence": paper_evidence(paper),
            "paper_decisions": self.paper_decisions.dashboard(),
            "paper_intraday": self.intraday.latest_coverage(),
            "paper_overnight": latest_checkpoint(self.intraday.path.parent),
        }

    def research_preference(self, data):
        fields = data.keys() - {"id"}
        if self.research_path is None or len(fields) != 1:
            raise ValueError("Select one research preference to update.")
        field = fields.pop()
        return set_research_preference(data.get("id"), field, data[field], path=self.research_path)

    def refresh(self):
        if not self.refresh_lock.acquire(blocking=False):
            raise RefreshInProgress
        warnings = []
        try:
            with self.mcp() as client:
                account = account_for(client, None)
                snapshot = get_snapshot(client, account)
                last_four = account["account_number"][-4:]
                snapshot["account_last4"] = last_four
                existing = list_snapshots(path=self.history_path, account_last4=last_four)
                captured_today = existing and datetime.fromisoformat(existing[0]["captured_at"]).astimezone(journal.EASTERN).date() == journal._now().date()
                if not captured_today or existing[0]["snapshot"] != _selected_snapshot(snapshot):
                    save_snapshot(snapshot, path=self.history_path)
                if snapshot.get("failed_quote_requests"):
                    warnings.append("Some closing quotes were unavailable. Their values are shown as missing.")
                try:
                    _save_trades(self.trade_path, _trade_report(client, account))
                except (CodexMcpError, OSError):
                    warnings.append("Saved portfolio snapshot, but could not refresh realized trades.")
                try:
                    _save_trades(self.cash_path, _cash_report(client, account, snapshot))
                except (CodexMcpError, OSError):
                    warnings.append("Could not check open orders for the buying power breakdown.")
            payload = self.read()
            if warnings:
                payload["warnings"] = warnings
            return payload
        finally:
            self.refresh_lock.release()

    def record(self, data):
        args = argparse.Namespace(
            symbol=_field(data, "symbol", journal._ticker, required=True),
            action=_field(data, "action", lambda value: _choice(value, journal.ACTIONS), required=True),
            thesis=_field(data, "thesis", journal._nonblank, required=True),
            invalidation=_field(data, "invalidation", journal._nonblank, required=True),
            review_on=_field(data, "review_on", journal._iso_date, required=True),
            reference_price=_field(data, "reference_price", journal._positive),
            size_usd=_field(data, "size_usd", journal._nonnegative),
            risk_usd=_field(data, "risk_usd", journal._nonnegative),
            decided_on=None,
            retrospective=False,
        )
        with closing(journal._connect(self.journal_path, write=True)) as connection:
            journal._record(connection, args, journal._now())
        return self.read()

    def review(self, data):
        decision_id = data.get("id")
        if type(decision_id) is not int or not 0 < decision_id < 2**63:
            raise ValueError("Select a valid decision to review.")
        if not self.journal_path.is_file():
            raise ValueError("No decisions have been recorded.")
        args = argparse.Namespace(
            id=decision_id,
            notes=_field(data, "notes", journal._nonblank, required=True),
            process=_field(data, "process", lambda value: _choice(value, journal.ASSESSMENTS)),
            observed_price=_field(data, "observed_price", journal._nonnegative),
            realized_pnl=_field(data, "realized_pnl", journal._amount),
            observed_on=None,
        )
        with closing(journal._connect(self.journal_path, write=True)) as connection:
            journal._review(connection, args, journal._now())
        return self.read()


class RefreshInProgress(Exception):
    pass


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, port, data=None, ui_path=UI_DIRECTORY):
        self.data = data if data is not None else DashboardData()
        self.ui_path = ui_path
        super().__init__(("127.0.0.1", port), DashboardHandler)


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "RobinhoodResearch"

    def log_message(self, format, *args):
        # A journal entry or a URL supplied by a rejected request should stay out of logs.
        pass

    def setup(self):
        self.request.settimeout(10)
        super().setup()

    def _send(self, status, body, content_type):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; object-src 'none'; img-src 'self' data:")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, status, payload):
        self._send(status, json.dumps(payload, allow_nan=False).encode(), "application/json; charset=utf-8")

    def _authorized(self, *, write=False):
        port = self.server.server_address[1]
        hosts = self.headers.get_all("Host") or []
        origins = self.headers.get_all("Origin") or []
        if len(hosts) != 1 or hosts[0] not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self._json(HTTPStatus.FORBIDDEN, {"error": "Use the dashboard's local address."})
            return False
        if (origins or write) and origins != [f"http://{hosts[0]}"]:
            self._json(HTTPStatus.FORBIDDEN, {"error": "The dashboard only accepts same-origin requests."})
            return False
        return True

    def _body(self):
        if self.headers.get("Transfer-Encoding") or self.headers.get_content_type() != "application/json":
            raise ValueError("Send the form as JSON.")
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit() or len(lengths[0]) > 5:
            raise ValueError("Send a valid JSON body.")
        length = int(lengths[0])
        if not 0 < length <= 16000:
            raise ValueError("Send a JSON body under 16 KB.")
        try:
            data = json.loads(self.rfile.read(length))
        except (TimeoutError, UnicodeError, ValueError, RecursionError):
            raise ValueError("Send a valid JSON body.") from None
        if not isinstance(data, dict):
            raise ValueError("Send a JSON object.")
        return data

    def do_GET(self):
        if not self._authorized():
            return
        if self.path == "/api/dashboard":
            if self.headers.get("Sec-Fetch-Site") in {"cross-site", "same-site"}:
                self._json(HTTPStatus.FORBIDDEN, {"error": "The dashboard only accepts same-origin requests."})
                return
            try:
                self._json(HTTPStatus.OK, self.server.data.read())
            except (OSError, ValueError, sqlite3.Error):
                self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not read dashboard data. Your local records were kept."})
            return
        asset = ASSETS.get(self.path)
        if asset is not None:
            name, content_type = asset
            try:
                content = (self.server.ui_path / name).read_bytes()
            except OSError:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Dashboard asset is unavailable."})
            else:
                self._send(HTTPStatus.OK, content, content_type)
            return
        self._json(HTTPStatus.NOT_FOUND, {"error": "Page not found."})

    def do_POST(self):
        if not self._authorized(write=True):
            return
        try:
            if self.path == "/api/refresh":
                self._body()
                payload = self.server.data.refresh()
            elif self.path == "/api/decisions":
                payload = self.server.data.record(self._body())
            elif self.path == "/api/reviews":
                payload = self.server.data.review(self._body())
            elif self.path == "/api/research/preferences":
                payload = self.server.data.research_preference(self._body())
            elif self.path == "/api/paper/analyze":
                symbol = _field(self._body(), "symbol", journal._ticker, required=True)
                payload = analyze(symbol)
            elif self.path == "/api/paper/earnings":
                self._body()
                payload = {"events": discover(7)}
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "Page not found."})
                return
            self._json(HTTPStatus.OK, payload)
        except RefreshInProgress:
            self._json(HTTPStatus.CONFLICT, {"error": "A portfolio refresh is already running."})
        except CodexMcpError:
            self._json(HTTPStatus.BAD_GATEWAY, {"error": "Could not refresh from Robinhood. Check that your Robinhood MCP is connected in Codex."})
        except ValueError as exc:
            self._json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except (OSError, sqlite3.Error, InvalidOperation):
            self._json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Could not complete the dashboard request. Check your local data and try again."})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="Local HTTP port (default: 8765).")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("port must be between 1 and 65535")
    try:
        server = DashboardServer(args.port)
    except OSError as exc:
        parser.exit(1, f"Could not bind the local dashboard port: {exc.strerror}.\n")
    with server:
        print(f"Dashboard: http://127.0.0.1:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
