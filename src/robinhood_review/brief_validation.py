"""Validate scheduled public research proposals before updating the board."""

from datetime import date, timedelta
import re

from .paper_decisions import public_url
from .research import DECISION_FIELDS, SOURCE_ROLES, SOURCE_STANCES, _normalize, _source, dashboard_ready


MAX_BRIEFS = 12
PUBLIC_KINDS = ("earnings", "news", "thesis")
TICKER = re.compile(r"[A-Z0-9][A-Z0-9.-]{0,14}", re.ASCII)
EVENT_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,79}")


def _date_ranges(today):
    recent = (today - timedelta(days=7), today)
    return {"news": recent, "earnings_results": recent,
            "earnings_preview": (today, today + timedelta(days=3)), "thesis": (today, today)}


def brief_date_ranges(today):
    """Return inclusive ISO date ranges for an Eastern session date."""
    return {kind: {"earliest": earliest.isoformat(), "latest": latest.isoformat()}
            for kind, (earliest, latest) in _date_ranges(today).items()}


def _date(value):
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.isoformat() == value else None


def _bounded_text(value, limit):
    if not isinstance(value, str):
        return None
    prefix = value.strip().encode("utf-8", "replace")[:limit].decode("utf-8", "ignore")
    printable = "".join(char if char.isprintable() else " " for char in prefix)
    return " ".join(printable.split()) or None


def _selected_text(data, limits):
    return {field: value for field, limit in limits.items()
            if (value := _bounded_text(data.get(field), limit)) is not None}


def _source_evidence(source):
    cleaned = _selected_text(source, {"label": 160, "finding": 340, "horizon": 120, "published_on": 32})
    role, stance = source.get("role"), source.get("stance")
    if role in SOURCE_ROLES:
        cleaned["role"] = role
    if stance in SOURCE_STANCES:
        cleaned["stance"] = stance
    url = source.get("url")
    if isinstance(url, str) and len(url.encode("utf-8", "replace")) <= 800:
        try:
            public_url(url)
            cleaned["url"] = _source({"label": "Source", "url": url})["url"]
        except ValueError:
            pass
    return cleaned


def _proposal_evidence(brief):
    cleaned = _selected_text(brief, {"title": 220, "summary": 650, "invalidation": 280})
    for field in ("evidence", "risks", "watch_next"):
        items = brief.get(field)
        if isinstance(items, list):
            cleaned[field] = [text for item in items[:4] if (text := _bounded_text(item, 280)) is not None]
    context = brief.get("decision_context")
    if isinstance(context, dict):
        cleaned["decision_context"] = _selected_text(context, dict.fromkeys(DECISION_FIELDS, 260))
    sources = brief.get("sources")
    if isinstance(sources, list):
        cleaned["sources"] = [_source_evidence(source) for source in sources[:5] if isinstance(source, dict)]
    return cleaned


class _RejectedBrief(ValueError):
    def __init__(self, reason, detail=None):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _validate(brief, symbols, today, ranges, expected_kind):
    ticker, kind, event = (brief.get(field) for field in ("ticker", "kind", "event_id"))
    if kind not in PUBLIC_KINDS:
        raise _RejectedBrief("invalid_kind")
    if expected_kind is not None and kind != expected_kind:
        raise _RejectedBrief("wrong_kind")
    if not isinstance(ticker, str) or not TICKER.fullmatch(ticker):
        raise _RejectedBrief("invalid_ticker")
    if ticker not in symbols:
        raise _RejectedBrief("symbol_outside_scope")
    if (not isinstance(event, str) or not EVENT_ID.fullmatch(event)
            or (kind == "earnings" and event not in {"preview", "results"})
            or (kind == "thesis" and event != "setup")):
        raise _RejectedBrief("invalid_event_id")
    event_date = _date(brief.get("event_date"))
    if event_date is None:
        raise _RejectedBrief("invalid_event_date")
    earliest, latest = ranges[f"earnings_{event}" if kind == "earnings" else kind]
    if not earliest <= event_date <= latest:
        raise _RejectedBrief("event_out_of_window", f"Expected {earliest} through {latest} inclusive.")
    requires_decision = kind in {"earnings", "thesis"}
    if requires_decision and not brief.get("decision_context"):
        raise _RejectedBrief("missing_decision_context")
    if not brief.get("sources"):
        raise _RejectedBrief("missing_sources")
    key = f"{kind}:{ticker}:{event_date}:{event}"
    try:
        clean = _normalize({**brief, "date": today.isoformat(), "key": key})
        for source in clean["sources"]:
            public_url(source["url"])
    except (ValueError, KeyError, TypeError) as exc:
        raise _RejectedBrief("invalid_brief", _bounded_text(str(exc), 240)) from None
    if not dashboard_ready(clean):
        roles = {source.get("role") for source in clean["sources"] if source.get("finding")}
        if "primary" not in roles:
            raise _RejectedBrief("missing_primary_source")
        if "independent" not in roles:
            raise _RejectedBrief("missing_independent_source")
        raise _RejectedBrief("sources_not_distinct")
    if requires_decision:
        attributed = [source for source in clean["sources"]
                      if source.get("role") != "independent" or source.get("stance")]
        if not dashboard_ready({**clean, "sources": attributed}):
            raise _RejectedBrief("missing_independent_stance")
    return event, clean


def review_briefs(data, symbols, today, *, expected_kind):
    """Return accepted (event, brief) pairs and receipts. None permits mixed Paper Lab research."""
    if expected_kind not in (None, "earnings", "news"):
        raise ValueError("Expected research kind must be earnings, news, or None for Paper Lab.")
    ranges = _date_ranges(today)
    symbols = set(symbols)
    accepted, receipts = [], []
    for ordinal, proposal in enumerate(data["briefs"], 1):
        brief = proposal if isinstance(proposal, dict) else {}
        receipt = {"ordinal": ordinal, "ticker": _bounded_text(brief.get("ticker"), 15),
                   "kind": _bounded_text(brief.get("kind"), 24), "event_id": _bounded_text(brief.get("event_id"), 80),
                   "event_date": _bounded_text(brief.get("event_date"), 32), "proposal": _proposal_evidence(brief)}
        if ordinal > MAX_BRIEFS:
            receipt.update(status="rejected", reason="proposal_limit")
        elif not isinstance(proposal, dict):
            receipt.update(status="rejected", reason="invalid_proposal")
        else:
            try:
                event, clean = _validate(brief, symbols, today, ranges, expected_kind)
            except _RejectedBrief as exc:
                receipt.update(status="rejected", reason=exc.reason)
                if exc.detail is not None:
                    receipt["detail"] = exc.detail
            else:
                accepted.append((event, clean))
                receipt.update(status="accepted", reason="accepted", key=clean["key"])
        receipts.append(receipt)
    return accepted, receipts
