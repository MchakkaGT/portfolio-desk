"""Append-only local research and performance records for forward paper trading.

The simulator has no brokerage client. A caller supplies observed quotes and fees.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from zoneinfo import ZoneInfo

from .data_paths import DATA_DIR
from .market import EXTENDED_QUOTE_AGE, EXTENDED_SLIPPAGE_BPS, ExtendedQuoteError, extended_equity_terms
from .market_sessions import in_regular_session, market_window
from .paper_sizing import CONCENTRATION_WARNING_PCT, allocation_pct


DEFAULT_PAPER_PATH = DATA_DIR / "paper.sqlite3"
EASTERN = ZoneInfo("America/New_York")
DEFAULT_CASH = Decimal("100000")
MAX_QUOTE_AGE = timedelta(seconds=120)
OUTCOME_WINDOW = timedelta(hours=24)
SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id=1),
    initial_cash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS predictions (
    id INTEGER PRIMARY KEY,
    created_at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('open','mark','close','observe','review','snapshot')),
    prediction_id INTEGER REFERENCES predictions(id),
    position_id INTEGER REFERENCES events(id),
    created_at TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS single_open ON events(prediction_id) WHERE kind='open';
CREATE UNIQUE INDEX IF NOT EXISTS single_close ON events(position_id) WHERE kind='close';
CREATE TABLE IF NOT EXISTS opportunity_keys (
    key TEXT PRIMARY KEY NOT NULL,
    prediction_id INTEGER NOT NULL UNIQUE REFERENCES predictions(id)
);
CREATE TABLE IF NOT EXISTS prediction_jobs (
    job_id TEXT PRIMARY KEY NOT NULL,
    prediction_id INTEGER NOT NULL UNIQUE REFERENCES predictions(id)
);
CREATE TABLE IF NOT EXISTS snapshot_keys (
    key TEXT PRIMARY KEY NOT NULL,
    event_id INTEGER NOT NULL UNIQUE REFERENCES events(id)
);
"""
IMMUTABILITY = "\n".join(
    f"CREATE TRIGGER IF NOT EXISTS {table}_no_{verb.lower()} BEFORE {verb} ON {table} "
    "BEGIN SELECT RAISE(ABORT, 'paper memory is append-only'); END;"
    for table in ("settings", "predictions", "events") for verb in ("UPDATE", "DELETE")
)
NO_REPLACE = "\n".join(
    f"CREATE TRIGGER IF NOT EXISTS {table}_no_replace BEFORE INSERT ON {table} "
    f"WHEN EXISTS (SELECT 1 FROM {table} WHERE id=NEW.id) "
    "BEGIN SELECT RAISE(ABORT, 'paper memory is append-only'); END;"
    for table in ("settings", "predictions", "events")
)


def _now():
    return datetime.now(timezone.utc)


def _amount(value, name, *, minimum=None, maximum=None):
    try:
        result = Decimal(str(value))
        if (not result.is_finite() or abs(result) >= Decimal("1e14")
                or result.as_tuple().exponent < -12):
            raise InvalidOperation
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"{name} must be a finite decimal with at most 12 places.") from None
    if minimum is not None and result < minimum or maximum is not None and result > maximum:
        raise ValueError(f"{name} is outside the allowed range.")
    return result


def _number(value):
    return None if value is None else format(value, "f")


def _money(value):
    return None if value is None else format(value, ".2f")


def _pct(value):
    return None if value is None else format(value, ".6f")


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} is required.")
    return value.strip()


def _timestamp(value, name):
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a timezone-aware timestamp.")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if result.tzinfo is not None:
            return result.astimezone(timezone.utc)
    except ValueError:
        pass
    raise ValueError(f"{name} must be a timezone-aware timestamp.")


def _dump(data):
    try:
        return json.dumps(data, allow_nan=False, sort_keys=True)
    except (ValueError, TypeError):
        raise ValueError("Research and performance records must be valid JSON.") from None


def _obj(value, name):
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object.")
    return value


def _id(value):
    if type(value) is not int or value <= 0 or value >= 2**63:
        raise ValueError("Expected a positive record ID.")
    return value


def _symbol(value):
    value = _text(value, "Ticker").upper()
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,14}", value):
        raise ValueError("Enter one stock ticker.")
    return value


def _instrument(value):
    data = _obj(value, "instrument")
    kind = data.get("kind")
    symbol = _symbol(data.get("symbol"))
    if kind == "stock":
        return {"kind": "stock", "symbol": symbol, "multiplier": 1}
    if kind != "option" or data.get("option_type") not in ("call", "put"):
        raise ValueError("Use a stock or a long call or put option.")
    try:
        expiration = date.fromisoformat(data.get("expiration", ""))
    except (TypeError, ValueError):
        raise ValueError("Option expiration must be a date (YYYY-MM-DD).") from None
    if data.get("multiplier", 100) != 100:
        raise ValueError("Only standard 100-share contracts are supported.")
    return {"kind": "option", "symbol": symbol, "multiplier": 100,
            "contract_id": _text(data.get("contract_id"), "Contract ID"),
            "option_type": data["option_type"], "expiration": expiration.isoformat(),
            "strike": _number(_amount(data.get("strike"), "strike", minimum=Decimal("0.000001")))}


def _prepare_prediction(raw, now):
    data = _obj(raw, "prediction")
    instrument = _instrument(data.get("instrument"))
    symbol = _symbol(data.get("symbol"))
    if symbol != instrument["symbol"]:
        raise ValueError("Prediction ticker must match its instrument.")
    direction = data.get("direction")
    if direction not in ("up", "down", "flat", "unspecified"):
        raise ValueError("Prediction direction must be up, down, flat, or unspecified.")
    days = data.get("horizon_days")
    if type(days) is not int or not 1 <= days <= 365:
        raise ValueError("horizon_days must be an integer between 1 and 365.")
    evidence = _obj(data.get("evidence"), "evidence")
    if not evidence:
        raise ValueError("Record at least one item of contemporaneous evidence.")
    if evidence.get("as_of") is not None and _timestamp(evidence["as_of"], "Evidence time") > now:
        raise ValueError("Evidence cannot be dated after the prediction.")
    for key in ("as_of", "created_at", "recorded_at", "outcome", "observations", "id"):
        if key in data:
            raise ValueError(f"{key} is assigned by the paper book.")
    clean = {"symbol": symbol, "strategy": _text(data.get("strategy"), "Strategy"),
             "instrument": instrument, "thesis": _text(data.get("thesis"), "Thesis"),
             "exit_plan": _text(data.get("exit_plan"), "Exit plan"), "direction": direction,
             "horizon_days": days, "evidence": evidence}
    for key in ("regime", "model_version", "judgment_version"):
        if data.get(key) is not None:
            clean[key] = _text(data[key], key)
    bounds = {
        "reference_price": (Decimal("0.000001"), None),
        "confidence": (Decimal(0), Decimal(1)),
        "expected_return_pct": (None, None),
        "expected_underlying_return_pct": (None, None),
        "max_loss_usd": (Decimal(0), None),
        "stop_loss_pct": (Decimal("0.000001"), Decimal(100)),
        "take_profit_pct": (Decimal("0.000001"), None),
    }
    for key, (minimum, maximum) in bounds.items():
        if data.get(key) is not None:
            clean[key] = _number(_amount(data[key], key, minimum=minimum, maximum=maximum))
    if "confidence" in clean and (direction == "unspecified" or "reference_price" not in clean):
        raise ValueError("Confidence needs a predeclared direction and reference price.")
    if data.get("exit_after") is not None:
        exit_after = _timestamp(data["exit_after"], "Exit time")
        if exit_after <= now:
            raise ValueError("Exit time must follow the prediction.")
        clean["exit_after"] = exit_after.isoformat()
    if instrument["kind"] == "option" and date.fromisoformat(instrument["expiration"]) < now.astimezone(EASTERN).date():
        raise ValueError("Cannot record a forward opportunity on an expired contract.")
    return clean


def _target(prediction):
    if prediction.get("exit_after"):
        return _timestamp(prediction["exit_after"], "Planned observation time")
    return _timestamp(prediction["created_at"], "Prediction time") + timedelta(days=prediction["horizon_days"])


def _quote(raw, instrument, now, *, execution, allow_extended=False):
    data = _obj(raw, "quote")
    expected = instrument.get("contract_id", instrument["symbol"])
    if data.get("instrument_id") != expected:
        raise ValueError("Quote instrument does not match the paper position.")
    extended = data.get("extended_market") is not None
    evidence = None
    if extended or (allow_extended and not in_regular_session(now)):
        if not allow_extended:
            raise ValueError("Extended-hours quotes require explicit paper authorization.")
        if instrument["kind"] != "stock":
            raise ExtendedQuoteError("extended_instrument", "timing", "Options require the regular U.S. session for paper execution.")
        if data.get("market_open") is False:
            raise ExtendedQuoteError("extended_window_unavailable", "timing", "The quoted market is closed.")
        evidence = extended_equity_terms(data, now, executable=execution or "book_source" in (data.get("extended_market") or {}))
    at = _timestamp(data.get("as_of"), "Quote time")
    if at > now or now - at > MAX_QUOTE_AGE:
        raise ValueError("Quote is stale or dated in the future. Obtain a fresh quote.")
    if execution and evidence is None and (
            not in_regular_session(at) or not in_regular_session(now)
            or now.astimezone(EASTERN).date() != at.astimezone(EASTERN).date() or data.get("market_open") is False):
        raise ValueError("Paper fills require a quote during the regular U.S. session.")
    bid = _amount(data.get("bid"), "bid", minimum=Decimal(0))
    ask = _amount(data.get("ask"), "ask", minimum=Decimal("0.000001"))
    if ask < bid:
        raise ValueError("Quote has a crossed spread.")
    clean = {"instrument_id": expected, "as_of": at.isoformat(),
             "source": _text(data.get("source"), "Quote source"),
             "bid": _number(bid), "ask": _number(ask)}
    if evidence is not None:
        clean["extended_market"] = evidence
    for key in ("bid_size", "ask_size", "implied_volatility", "underlying_price", "benchmark_price"):
        if data.get(key) is not None:
            minimum = Decimal("0.000001") if key in ("underlying_price", "benchmark_price") else Decimal(0)
            clean[key] = _number(_amount(data[key], key, minimum=minimum))
    return clean


def _execution(quote, instrument, quantity, fee, slippage_bps, *, side):
    fee = _amount(fee, "fee", minimum=Decimal(0))
    if "extended_market" in quote:
        if quantity != quantity.to_integral_value():
            raise ExtendedQuoteError("extended_fractional_quantity", "risk", "Extended-hours paper fills require whole shares.",
                                     observed={"quantity": _number(quantity)})
        bid_size, ask_size = (Decimal(quote[f"{leg}_size"]) for leg in ("bid", "ask"))
        if min(bid_size, ask_size) < quantity:
            raise ExtendedQuoteError("extended_insufficient_depth", "liquidity", "Paper quantity exceeds displayed two-sided extended-hours depth.",
                                     observed={"bid_size": _number(bid_size), "ask_size": _number(ask_size)},
                                     threshold={"minimum_size": _number(quantity)})
        touch = Decimal(quote["ask" if side == "buy" else "bid"])
        adjustment = EXTENDED_SLIPPAGE_BPS / Decimal(10000)
        limit = touch * (1 + adjustment if side == "buy" else 1 - adjustment)
        gross = touch * quantity * instrument["multiplier"]
        return {"price": _number(touch), "quote": quote, "quantity": _number(quantity),
                "gross": _number(gross), "fee": _number(fee), "slippage_bps": _number(EXTENDED_SLIPPAGE_BPS),
                "slippage_cost": _number(gross * adjustment), "limit_price": _number(limit),
                "execution_style": "extended_marketable_limit"}
    size_key = "ask_size" if side == "buy" else "bid_size"
    if instrument["kind"] == "option" and size_key not in quote:
        raise ValueError("An option fill requires observed displayed size on the executable side.")
    if size_key in quote and Decimal(quote[size_key]) < quantity:
        raise ValueError("Paper quantity exceeds displayed quote size.")
    slippage = _amount(slippage_bps, "slippage bps", minimum=Decimal(0), maximum=Decimal(1000))
    touch = Decimal(quote["ask" if side == "buy" else "bid"])
    if touch <= 0:
        raise ValueError("Cannot simulate a fill with no executable quote.")
    adjustment = slippage / Decimal(10000)
    price = touch * (1 + adjustment if side == "buy" else 1 - adjustment)
    price = price.quantize(Decimal("0.000001"), rounding=ROUND_CEILING if side == "buy" else ROUND_FLOOR)
    if price <= 0:
        raise ValueError("The simulated execution price rounds to zero.")
    gross = price * quantity * instrument["multiplier"]
    return {"price": _number(price), "quantity": _number(quantity), "gross": _number(gross),
            "fee": _number(fee), "slippage_bps": _number(slippage), "quote": quote}


def _execution_cost(fill):
    return Decimal(fill["fee"]) + Decimal(fill.get("slippage_cost", "0"))


def _planned_exit_reason(opened, prediction, quote):
    at = _timestamp(quote["as_of"], "Quote time")
    if at <= _timestamp(opened["quote"]["as_of"], "Entry quote time"):
        raise ValueError("Exit signal needs a quote after the entry quote.")
    if prediction.get("exit_after") and at >= _target(prediction):
        return "time"
    entry_cost = Decimal(opened["entry_cost"])
    value = Decimal(quote["bid"]) * Decimal(opened["quantity"]) * prediction["instrument"]["multiplier"]
    change = (value / entry_cost - 1) * 100
    if prediction.get("stop_loss_pct") and change <= -Decimal(prediction["stop_loss_pct"]):
        return "stop_loss"
    if prediction.get("take_profit_pct") and change >= Decimal(prediction["take_profit_pct"]):
        return "take_profit"
    return None


def _decode(row):
    return {"id": row["id"], "created_at": row["created_at"], **json.loads(row["data"])}


class PaperBook:
    """Independent local cash-only portfolio, with immutable predictions and outcomes."""

    def __init__(self, path=DEFAULT_PAPER_PATH, *, clock=_now):
        self.path = Path(path)
        self.clock = clock

    @contextmanager
    def _write(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
        with closing(sqlite3.connect(self.path, timeout=10)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + IMMUTABILITY + "\n" + NO_REPLACE)
            yield db

    def _event(self, db, kind, now, data, *, prediction_id=None, position_id=None):
        id_ = db.execute(
            "INSERT INTO events(kind,prediction_id,position_id,created_at,data) VALUES (?,?,?,?,?)",
            (kind, prediction_id, position_id, now.isoformat(), _dump(data)),
        ).lastrowid
        return {"id": id_, "kind": kind, "prediction_id": prediction_id, "position_id": position_id,
                "created_at": now.isoformat(), **data}

    def _prediction(self, db, prediction_id):
        row = db.execute("SELECT * FROM predictions WHERE id=?", (_id(prediction_id),)).fetchone()
        if row is None:
            raise ValueError("Prediction not found.")
        return _decode(row)

    def _position(self, db, position_id):
        row = db.execute("SELECT * FROM events WHERE id=? AND kind='open'", (_id(position_id),)).fetchone()
        if row is None:
            raise ValueError("Paper position not found.")
        if db.execute("SELECT 1 FROM events WHERE position_id=? AND kind='close'", (position_id,)).fetchone():
            raise ValueError("Paper position is already closed.")
        return _decode(row), self._prediction(db, row["prediction_id"])

    def _initial(self, db):
        row = db.execute("SELECT initial_cash FROM settings WHERE id=1").fetchone()
        return Decimal(row[0]) if row else DEFAULT_CASH

    def _cash(self, db):
        cash = self._initial(db)
        for row in db.execute("SELECT kind,data FROM events WHERE kind IN ('open','close') ORDER BY id"):
            event = json.loads(row["data"])
            gross, cost = Decimal(event["gross"]), _execution_cost(event)
            cash += gross - cost if row["kind"] == "close" else -gross - cost
        return cash

    def configure(self, initial_cash):
        cash = _amount(initial_cash, "Initial cash", minimum=Decimal("0.01"))
        with self._write() as db:
            if db.execute("SELECT 1 FROM settings").fetchone() or db.execute("SELECT 1 FROM events").fetchone():
                raise ValueError("Initial cash is fixed after configuration or the first performance event.")
            db.execute("INSERT INTO settings VALUES (1,?)", (_number(cash),))
        return {"initial_cash": _money(cash)}

    def predict(self, prediction):
        now = self.clock()
        raw = _obj(prediction, "prediction")
        key = raw.get("opportunity_key")
        job_id = raw.get("scheduled_job_id")
        if key is not None and (not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9:._-]{1,180}", key)):
            raise ValueError("Invalid paper opportunity key.")
        if job_id is not None and (not key or not isinstance(job_id, str) or not re.fullmatch(r"paper-[A-Za-z0-9-]{1,80}", job_id)):
            raise ValueError("Invalid paper execution ID.")
        with self._write() as db:
            if job_id is not None:
                prior = db.execute("SELECT prediction_id FROM prediction_jobs WHERE job_id=?", (job_id,)).fetchone()
                if prior:
                    return self._prediction(db, prior[0])
            if key is not None:
                prior = db.execute("SELECT prediction_id FROM opportunity_keys WHERE key=?", (key,)).fetchone()
                if prior:
                    return self._prediction(db, prior[0])
            data = _prepare_prediction(raw, now)
            if key is not None:
                data["opportunity_key"] = key
            if job_id is not None:
                data["scheduled_job_id"] = job_id
            id_ = db.execute("INSERT INTO predictions(created_at,data) VALUES (?,?)",
                             (now.isoformat(), _dump(data))).lastrowid
            if key is not None:
                db.execute("INSERT INTO opportunity_keys VALUES (?,?)", (key, id_))
            if job_id is not None:
                db.execute("INSERT INTO prediction_jobs VALUES (?,?)", (job_id, id_))
        return {"id": id_, "created_at": now.isoformat(), **data}

    def open(self, prediction_id, quote, quantity, *, fee="0", slippage_bps="0", validation=None,
             practice_limits=False, allow_extended=False):
        qty = _amount(quantity, "Quantity", minimum=Decimal("0.000001"))
        if validation is not None and _obj(validation, "validation").get("can_paper_trade") is not True:
            raise ValueError("The recorded validation did not approve paper practice.")
        with self._write() as db:
            now = self.clock()
            pred = self._prediction(db, prediction_id)
            if pred["strategy"].casefold() == "pass":
                raise ValueError("A recorded pass cannot become a paper trade.")
            if db.execute("SELECT 1 FROM events WHERE prediction_id=? AND kind='open'", (prediction_id,)).fetchone():
                raise ValueError("This prediction already has a paper position.")
            if db.execute("SELECT 1 FROM events WHERE prediction_id=? AND kind='observe'", (prediction_id,)).fetchone():
                raise ValueError("Cannot enter after an outcome has been recorded.")
            if now >= _target(pred):
                raise ValueError("Cannot enter at or after the planned exit time.")
            deadline = pred.get("evidence", {}).get("entry_deadline") if practice_limits else None
            if deadline is not None and now >= _timestamp(deadline, "Entry deadline"):
                raise ValueError("The scheduled opportunity is past its entry deadline.")
            instrument = pred["instrument"]
            if instrument["kind"] == "option":
                if qty != qty.to_integral_value():
                    raise ValueError("Options require a whole number of contracts.")
                if date.fromisoformat(instrument["expiration"]) < now.astimezone(EASTERN).date():
                    raise ValueError("Cannot open an expired contract.")
            market = _quote(quote, instrument, now, execution=True, allow_extended=allow_extended)
            if _timestamp(market["as_of"], "Quote time") < _timestamp(pred["created_at"], "Prediction time") - MAX_QUOTE_AGE:
                raise ValueError("Entry quote must be contemporaneous with the prediction.")
            fill = _execution(market, instrument, qty, fee, slippage_bps, side="buy")
            cost = Decimal(fill["gross"]) + _execution_cost(fill)
            cash = self._cash(db)
            if practice_limits:
                state = self._summary(db)
                positions = state["open_positions"]
                same_symbol = [p for p in positions if p["instrument"]["symbol"] == pred["symbol"]]
                exposure = sum((Decimal(p["market_value"] or p["entry_cost"]) for p in same_symbol), Decimal(0))
                plan = pred["evidence"].get("sizing")
                if plan is not None:
                    live_budget = cash * allocation_pct(plan) / 100
                    loss_budget = min(live_budget, Decimal(plan["budget_usd"]))
                    if qty > Decimal(str(plan["quantity"])) or cost + Decimal(fill["fee"]) > loss_budget:
                        raise ValueError("The paper fill would exceed the recorded size or its available cash allocation.")
                if len(positions) >= 3 or state["equity"] is None or Decimal(state["equity"]) <= 0:
                    raise ValueError("Paper risk limits changed before the fill could commit.")
                concentration = (exposure + cost) * 100 / Decimal(state["equity"])
                fill["symbol_concentration_pct"] = _number(concentration)
                limits = (pred["evidence"].get("execution", {}).get("max_concentration_pct"),
                          (validation or {}).get("max_concentration_pct"))
                if any(limit is not None for limit in limits):
                    basis = sum((Decimal(p["entry_cost"]) for p in same_symbol), Decimal(0))
                    protected_pct = (max(basis, exposure) + cost) * 100 / Decimal(state["equity"])
                    if any(protected_pct > Decimal(str(limit)) for limit in limits if limit is not None):
                        raise ValueError("Paper risk limits changed before the fill could commit.")
                fill["symbol_concentration_warning"] = concentration > CONCENTRATION_WARNING_PCT
            if cost > cash:
                raise ValueError("Insufficient virtual buying power.")
            if pred.get("max_loss_usd") is not None and cost > Decimal(pred["max_loss_usd"]):
                raise ValueError("Maximum loss exceeds the recorded risk budget.")
            fill["entry_cost"] = _number(cost)
            if validation is not None:
                fill["validation"] = validation
            return self._event(db, "open", now, fill, prediction_id=prediction_id)

    def close(self, position_id, quote, *, fee="0", slippage_bps="0", reason="manual", allow_extended=False):
        with self._write() as db:
            now = self.clock()
            opened, pred = self._position(db, position_id)
            instrument = pred["instrument"]
            if instrument["kind"] == "option" and date.fromisoformat(instrument["expiration"]) < now.astimezone(EASTERN).date():
                raise ValueError("Expired options require a recorded settlement observation.")
            market = _quote(quote, instrument, now, execution=True, allow_extended=allow_extended)
            if _timestamp(market["as_of"], "Quote time") <= _timestamp(opened["quote"]["as_of"], "Entry quote time"):
                raise ValueError("Closing quote must follow the entry quote.")
            if reason == "time" and _timestamp(market["as_of"], "Quote time") < _target(pred):
                raise ValueError("Timed exit requires a quote at or after the planned exit.")
            if "extended_market" in market and (
                    reason not in {"time", "stop_loss", "take_profit"} or _planned_exit_reason(opened, pred, market) != reason):
                raise ExtendedQuoteError("extended_exit_signal", "risk", "An extended-hours paper exit requires the original position's triggered exit rule.")
            last = db.execute("SELECT data FROM events WHERE position_id=? AND kind='mark' ORDER BY id DESC LIMIT 1", (position_id,)).fetchone()
            if last and _timestamp(market["as_of"], "Quote time") < _timestamp(json.loads(last[0])["quote"]["as_of"], "Last mark"):
                raise ValueError("Closing quote cannot precede the latest observed mark.")
            fill = _execution(market, instrument, Decimal(opened["quantity"]), fee, slippage_bps, side="sell")
            fill["reason"] = _text(reason, "Close reason")
            if self._cash(db) + Decimal(fill["gross"]) < _execution_cost(fill):
                raise ValueError("Insufficient virtual cash to pay the closing fee.")
            return self._event(db, "close", now, fill, prediction_id=pred["id"], position_id=position_id)

    def settle(self, position_id, settlement):
        """Record expiration as intrinsic cash equivalent, never exercise or share delivery."""
        now = self.clock()
        data = _obj(settlement, "settlement")
        with self._write() as db:
            opened, pred = self._position(db, position_id)
            instrument = pred["instrument"]
            if instrument["kind"] != "option":
                raise ValueError("Only an option position has an expiration settlement.")
            expiry = date.fromisoformat(instrument["expiration"])
            observed_at = _timestamp(data.get("observed_at"), "Settlement timestamp")
            if (observed_at > now or observed_at.astimezone(EASTERN).date() != expiry
                    or observed_at.astimezone(EASTERN).time() not in {time(13), time(16)}):
                raise ValueError("Use the official expiration session closing observation (4 p.m. or verified early close).")
            underlying = _amount(data.get("underlying_price"), "Settlement underlying price", minimum=Decimal("0.000001"))
            strike = Decimal(instrument["strike"])
            intrinsic = max(Decimal(0), underlying - strike if instrument["option_type"] == "call" else strike - underlying)
            qty = Decimal(opened["quantity"])
            fee = _amount(data.get("fee", "0"), "Settlement fee", minimum=Decimal(0))
            gross = intrinsic * qty * instrument["multiplier"]
            if self._cash(db) + gross < fee:
                raise ValueError("Insufficient virtual cash to pay the settlement fee.")
            quote = {"as_of": observed_at.isoformat(), "underlying_price": _number(underlying),
                     "source": _text(data.get("source"), "Settlement source")}
            if data.get("benchmark_price") is not None:
                quote["benchmark_price"] = _number(_amount(data["benchmark_price"], "Benchmark", minimum=Decimal("0.000001")))
            return self._event(db, "close", now, {
                "price": _number(intrinsic), "quantity": _number(qty), "gross": _number(gross),
                "fee": _number(fee), "quote": quote, "slippage_bps": "0", "reason": "expiration_cash_equivalent",
            }, prediction_id=pred["id"], position_id=position_id)

    def mark(self, position_id, quote, *, allow_extended=False):
        with self._write() as db:
            now = self.clock()
            opened, pred = self._position(db, position_id)
            market = _quote(quote, pred["instrument"], now, execution=False, allow_extended=allow_extended)
            last = db.execute("SELECT data FROM events WHERE position_id=? AND kind='mark' ORDER BY id DESC LIMIT 1", (position_id,)).fetchone()
            prior = json.loads(last[0])["quote"] if last else opened["quote"]
            if _timestamp(market["as_of"], "Quote time") <= _timestamp(prior["as_of"], "Previous mark"):
                raise ValueError("Mark must use a new, later quote.")
            return self._event(db, "mark", now, {"quote": market},
                               prediction_id=pred["id"], position_id=position_id)

    def exit_reason(self, position_id, quote, *, allow_extended=False):
        if not self.path.exists():
            raise ValueError("Paper position not found.")
        with closing(self._read_connection()) as db:
            opened, pred = self._position(db, position_id)
        market = _quote(quote, pred["instrument"], self.clock(), execution=True, allow_extended=allow_extended)
        return _planned_exit_reason(opened, pred, market)

    def observe(self, prediction_id, observation, *, first_only=False):
        now = self.clock()
        data = _obj(observation, "observation")
        observed_at = _timestamp(data.get("observed_at"), "Observed time")
        with self._write() as db:
            pred = self._prediction(db, prediction_id)
            target = _target(pred)
            if not target <= observed_at <= min(now, target + OUTCOME_WINDOW):
                raise ValueError("Observation must be within 24 hours after the planned horizon and no later than now.")
            prior = db.execute("SELECT * FROM events WHERE prediction_id=? AND kind='observe' ORDER BY id DESC LIMIT 1",
                               (prediction_id,)).fetchone()
            if prior and first_only:
                return _decode(prior)
            if prior and observed_at <= _timestamp(json.loads(prior["data"])["observed_at"], "Previous observation"):
                raise ValueError("Observation must be later than the last recorded observation.")
            price = _amount(data.get("underlying_price"), "Observed underlying price", minimum=Decimal(0))
            ret = (price / Decimal(pred["reference_price"]) - 1) * 100 if pred.get("reference_price") else None
            direction = None if ret is None else "up" if ret > Decimal(".25") else "down" if ret < Decimal("-.25") else "flat"
            correct = direction == pred["direction"] if direction and pred["direction"] != "unspecified" else None
            outcome = {"observed_at": observed_at.isoformat(), "target_at": target.isoformat(), "underlying_price": _number(price),
                       "source": _text(data.get("source"), "Observation source"), "underlying_return_pct": _pct(ret),
                       "actual_direction": direction, "direction_correct": correct}
            if ret is not None and pred.get("expected_underlying_return_pct") is not None:
                outcome["expected_return_error_pct"] = _pct(ret - Decimal(pred["expected_underlying_return_pct"]))
            if correct is not None and pred.get("confidence") is not None:
                outcome["confidence_brier"] = _pct((Decimal(pred["confidence"]) - int(correct)) ** 2)
            if data.get("notes") is not None:
                outcome["notes"] = _text(data["notes"], "Outcome notes")
            return self._event(db, "observe", now, outcome, prediction_id=prediction_id)

    def review(self, position_id, feedback, *, automated_policy=None):
        """Append an interpretation after a completed trade, separate from observations."""
        position_id = _id(position_id)
        raw = _obj(feedback, "trade review")
        data = {"assessment": _text(raw.get("assessment"), "Review assessment")}
        for key in ("assumptions_supported", "assumptions_refuted", "risks_missed", "unknowns"):
            if key in raw:
                if not isinstance(raw[key], list):
                    raise ValueError(f"{key} must be an array of notes.")
                data[key] = [_text(item, key) for item in raw[key]]
        now = self.clock()
        with self._write() as db:
            if automated_policy is not None:
                data["automated_policy"] = _text(automated_policy, "Review policy")
                existing = db.execute("SELECT * FROM events WHERE position_id=? AND kind='review' "
                                      "AND json_extract(data,'$.automated_policy')=?", (position_id, automated_policy)).fetchone()
                if existing:
                    return _decode(existing)
            row = db.execute("SELECT prediction_id FROM events WHERE position_id=? AND kind='close'",
                             (position_id,)).fetchone()
            if row is None:
                raise ValueError("A trade review requires a closed paper position.")
            return self._event(db, "review", now, data,
                               prediction_id=row["prediction_id"], position_id=position_id)

    def _read_connection(self):
        db = sqlite3.connect(f"{self.path.resolve().as_uri()}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
        return db

    def get_prediction(self, prediction_id):
        prediction = next((p for p in self.summary()["predictions"] if p["id"] == _id(prediction_id)), None)
        if prediction is None:
            raise ValueError("Prediction not found.")
        return prediction

    def find_prediction(self, opportunity_key):
        if not self.path.is_file():
            return None
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='opportunity_keys'").fetchone():
                return None
            row = db.execute("SELECT prediction_id FROM opportunity_keys WHERE key=?", (opportunity_key,)).fetchone()
            return self._prediction(db, row[0]) if row else None

    def prediction_for_job(self, job_id):
        if not self.path.is_file():
            return None
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='prediction_jobs'").fetchone():
                return None
            row = db.execute("SELECT prediction_id FROM prediction_jobs WHERE job_id=?", (job_id,)).fetchone()
            return self._prediction(db, row[0]) if row else None

    def entry_for(self, prediction_id):
        if not self.path.is_file():
            return None
        with closing(self._read_connection()) as db:
            row = db.execute("SELECT * FROM events WHERE kind='open' AND prediction_id=?",
                             (_id(prediction_id),)).fetchone()
            return {**_decode(row), "kind": "open"} if row else None

    def get_position(self, position_id):
        position_id = _id(position_id)
        state = self.summary()
        position = next((p for group in ("open_positions", "trade_history")
                         for p in state[group] if p["id"] == position_id), None)
        if position is None:
            raise ValueError("Paper position not found.")
        return position

    def saved_snapshot(self, key):
        if not self.path.is_file():
            return None
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='snapshot_keys'").fetchone():
                return None
            row = db.execute("SELECT events.* FROM snapshot_keys JOIN events ON events.id=event_id WHERE key=?",
                             (key,)).fetchone()
            return {**_decode(row), "kind": "snapshot"} if row else None

    def snapshot(self, benchmark_quote=None, *, key=None):
        now = self.clock()
        with self._write() as db:
            if key is not None:
                row = db.execute("SELECT events.* FROM snapshot_keys JOIN events ON events.id=event_id WHERE key=?",
                                 (key,)).fetchone()
                if row:
                    return {**_decode(row), "kind": "snapshot"}
            state = self._summary(db)
            payload = {"equity": state["equity"], "cash": state["cash"]}
            if benchmark_quote is not None:
                raw = _obj(benchmark_quote, "benchmark quote")
                at = _timestamp(raw.get("as_of"), "Benchmark quote time")
                if at > now or now - at > MAX_QUOTE_AGE or raw.get("symbol") != "SPY":
                    raise ValueError("Use a fresh observed SPY price for the equity comparison.")
                payload["benchmark_price"] = _number(_amount(raw.get("price"), "Benchmark", minimum=Decimal("0.000001")))
                payload["benchmark_as_of"] = at.isoformat()
                payload["benchmark_source"] = _text(raw.get("source"), "Benchmark source")
            if state["equity"] is None:
                raise ValueError("Refresh the open positions before recording equity.")
            event = self._event(db, "snapshot", now, payload)
            if key is not None:
                db.execute("INSERT INTO snapshot_keys VALUES (?,?)", (key, event["id"]))
            return event

    def summary(self):
        if not self.path.is_file():
            return self._summary(None)
        with closing(self._read_connection()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone():
                return self._summary(None)
            db.execute("BEGIN")
            return self._summary(db)

    def _summary(self, db):
        now = self.clock()
        initial = self._initial(db) if db else DEFAULT_CASH
        cash = self._cash(db) if db else initial
        predictions = {row["id"]: {**_decode(row), "observations": []}
                       for row in db.execute("SELECT * FROM predictions ORDER BY id") } if db else {}
        events = [{**_decode(row), "kind": row["kind"], "prediction_id": row["prediction_id"], "position_id": row["position_id"]}
                  for row in db.execute("SELECT * FROM events ORDER BY id")] if db else []
        marks, closes, reviews, equity_history = {}, {}, {}, []
        for event in events:
            kind = event["kind"]
            if kind == "observe":
                predictions[event["prediction_id"]]["observations"].append(event)
            elif kind == "mark":
                marks[event["position_id"]] = event
            elif kind == "close":
                closes[event["position_id"]] = event
            elif kind == "review":
                reviews.setdefault(event["position_id"], []).append(event)
            elif kind == "snapshot":
                equity_history.append(event)
        completed, opened_positions, position_values = [], [], []
        for opened in (event for event in events if event["kind"] == "open"):
            pred = predictions[opened["prediction_id"]]
            qty = Decimal(opened["quantity"])
            entry = Decimal(opened["entry_cost"])
            instrument = pred["instrument"]
            pos = {"id": opened["id"], "prediction_id": pred["id"], "prediction": pred, "instrument": instrument,
                   "quantity": opened["quantity"], "entry_price": opened["price"], "entry_cost": _money(entry),
                   "opened_at": opened["created_at"], "entry_execution": opened}
            closed = closes.get(opened["id"])
            if closed is None:
                market = marks.get(opened["id"], opened)["quote"]
                expired = instrument["kind"] == "option" and (
                    now.astimezone(EASTERN).date() > date.fromisoformat(instrument["expiration"])
                    or now.astimezone(EASTERN).date() == date.fromisoformat(instrument["expiration"])
                    and now.astimezone(EASTERN).time() >= time(16)
                )
                proof = market.get("extended_market")
                window = market_window(now) if proof else None
                same_session = not proof or (window is not None and window.name == proof["session"]
                                             and window.trading_day.isoformat() == proof["trading_day"])
                max_age = EXTENDED_QUOTE_AGE if proof else MAX_QUOTE_AGE
                fresh = not expired and same_session and timedelta(0) <= now - _timestamp(market["as_of"], "Quote time") <= max_age
                value = qty * Decimal(market["bid"]) * instrument["multiplier"] if fresh else None
                position_values.append(value)
                pos.update(last_price=market["bid"], quote_as_of=market["as_of"],
                           quote_status="fresh" if fresh else "awaiting_settlement" if expired else "stale",
                           market_value=_money(value), unrealized_pnl=_money(value - entry if value is not None else None))
                opened_positions.append(pos)
                continue
            exit_net = Decimal(closed["gross"]) - _execution_cost(closed)
            pnl = exit_net - entry
            ret = (exit_net / entry - 1) * 100
            old_benchmark, new_benchmark = opened["quote"].get("benchmark_price"), closed["quote"].get("benchmark_price")
            bench = (Decimal(new_benchmark) / Decimal(old_benchmark) - 1) * 100 if old_benchmark and new_benchmark else None
            planned = pred.get("expected_return_pct")
            iv_before, iv_after = opened["quote"].get("implied_volatility"), closed["quote"].get("implied_volatility")
            pos.update(exit_price=closed["price"], closed_at=closed["created_at"], realized_pnl=_money(pnl),
                       return_pct=_pct(ret), benchmark_return_pct=_pct(bench),
                       active_return_pct=_pct(ret - bench if bench is not None else None),
                       expected_return_error_pct=_pct(ret - Decimal(planned) if planned is not None else None),
                       implied_volatility_change=_number(Decimal(iv_after) - Decimal(iv_before)) if iv_after is not None and iv_before is not None else None,
                       outcome={"reason": closed["reason"], "holding_seconds": int(
                           (_timestamp(closed["created_at"], "Close time") - _timestamp(opened["created_at"], "Open time")).total_seconds()),
                           "latest_observation": pred["observations"][-1] if pred["observations"] else None},
                       exit_execution=closed, reviews=reviews.get(opened["id"], []))
            completed.append(pos)
        realized = sum((Decimal(p["exit_execution"]["gross"]) - _execution_cost(p["exit_execution"])
                        - Decimal(p["entry_execution"]["entry_cost"]) for p in completed), Decimal(0))
        known = all(value is not None for value in position_values)
        marked_value = sum(position_values, Decimal(0)) if known else None
        equity = cash + marked_value if marked_value is not None else None
        unrealized = marked_value - sum((Decimal(p["entry_execution"]["entry_cost"]) for p in opened_positions), Decimal(0)) if known else None
        peak, max_drawdown = initial, Decimal(0)
        for point in equity_history:
            value = Decimal(point["equity"])
            peak = max(peak, value)
            max_drawdown = max(max_drawdown, (1 - value / peak) * 100)
        paired = [point for point in equity_history if point.get("benchmark_price")]
        benchmark = None
        if len(paired) >= 2:
            first, last = paired[0], paired[-1]
            spy = (Decimal(last["benchmark_price"]) / Decimal(first["benchmark_price"]) - 1) * 100
            portfolio = (Decimal(last["equity"]) / Decimal(first["equity"]) - 1) * 100 if Decimal(first["equity"]) > 0 else None
            benchmark = {"symbol": "SPY", "samples": len(paired), "start": first["created_at"], "end": last["created_at"],
                         "price_return_pct": _pct(spy), "portfolio_return_pct": _pct(portfolio),
                         "active_return_pct": _pct(portfolio - spy if portfolio is not None else None)}
        # Use the first observed outcome for scoring; later notes and observations do not overwrite it.
        observations = [p["observations"][0] for p in predictions.values() if p["observations"]]
        assessed = [o for o in observations if o["direction_correct"] is not None]
        calibrated = [Decimal(o["confidence_brier"]) for o in assessed if "confidence_brier" in o]
        wins = sum(Decimal(p["realized_pnl"]) > 0 for p in completed)
        losses = sum(Decimal(p["realized_pnl"]) < 0 for p in completed)
        return {
            "initial_cash": _money(initial), "cash": _money(cash), "buying_power": _money(cash),
            "equity": _money(equity), "net_pnl": _money(equity - initial if equity is not None else None),
            "realized_pnl": _money(realized), "unrealized_pnl": _money(unrealized),
            "max_drawdown_pct": _pct(max_drawdown) if len(equity_history) >= 2 else None,
            "closed_trades": len(completed), "wins": wins, "losses": losses,
            "open_positions": opened_positions, "trade_history": list(reversed(completed)),
            "predictions": list(reversed(list(predictions.values()))), "equity_history": equity_history,
            "strategy_performance": _groups(completed, "strategy"), "ticker_performance": _groups(completed, "symbol"),
            "regime_performance": _groups(completed, "regime"), "model_performance": _groups(completed, "model_version"),
            "judgment_performance": _groups(completed, "judgment_version"),
            "prediction_accuracy": {"observations": len(assessed),
                                    "correct": sum(o["direction_correct"] for o in assessed)},
            "confidence_calibration": {"observations": len(calibrated),
                                       "brier_score": _pct(sum(calibrated) / len(calibrated)) if calibrated else None},
            "benchmark": benchmark, "evidence_status": "forward_paper_evidence_only",
            "execution_assumptions": [
                "Long stock and standard long options only. Cash-funded, with no margin or short exposure.",
                "Regular-session entry at ask plus supplied slippage. Regular-session exit at bid minus supplied slippage. Fees are explicit inputs.",
                "Approved extended stock fills use verified displayed prices and a separate 15 bps execution cost.",
                "Options require displayed quote size. Equity marks use the bid and become unavailable when stale.",
                "Expiration uses an explicitly sourced cash equivalent of intrinsic value, without exercise or share delivery.",
                "Benchmarks are price returns for matched observations; equity drawdown uses recorded snapshots.",
            ],
        }


def _groups(trades, key):
    groups = {}
    for trade in trades:
        name = trade["prediction"].get(key) or "unspecified"
        row = groups.setdefault(name, {"trades": 0, "net_pnl": Decimal(0), "returns": Decimal(0), "wins": 0})
        pnl = Decimal(trade["realized_pnl"])
        row["trades"] += 1
        row["net_pnl"] += pnl
        row["returns"] += Decimal(trade["return_pct"])
        row["wins"] += pnl > 0
    return {name: {"trades": row["trades"], "wins": row["wins"], "net_pnl": _money(row["net_pnl"]),
                   "mean_return_pct": _pct(row["returns"] / row["trades"])} for name, row in sorted(groups.items())}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_PAPER_PATH)
    parser.add_argument("command", choices=("configure", "predict", "open", "close", "mark", "observe", "review", "settle",
                                            "snapshot", "exit-reason", "summary"))
    args = parser.parse_args(argv)
    book = PaperBook(args.db)
    try:
        if args.command == "summary":
            result = book.summary()
        else:
            payload = _obj(json.load(sys.stdin), "input")
            if args.command == "predict":
                result = book.predict(payload)
            elif args.command == "observe":
                prediction_id = payload.pop("prediction_id")
                result = book.observe(prediction_id, payload)
            elif args.command == "settle":
                position_id = payload.pop("position_id")
                result = book.settle(position_id, payload)
            elif args.command == "review":
                position_id = payload.pop("position_id")
                result = book.review(position_id, payload)
            else:
                result = getattr(book, args.command.replace("-", "_"))(**payload)
    except (ValueError, OSError, sqlite3.Error, TypeError, KeyError, InvalidOperation) as exc:
        print(f"Paper book: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
