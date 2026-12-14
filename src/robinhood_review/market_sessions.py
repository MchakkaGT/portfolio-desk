"""Conservative US paper execution calendar; all times are Eastern.

Published calendar: https://www.nyse.com/trade/hours-calendars
Extend the verified coverage before enabling a new year. Stops and entries
still require fresh displayed prices; calendar membership alone is not a quote.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo


EASTERN = ZoneInfo("America/New_York")
CLOSED = frozenset(date.fromisoformat(day) for day in """
2026-01-01 2026-01-19 2026-02-16 2026-04-03 2026-05-25 2026-06-19
2026-07-03 2026-09-07 2026-11-26 2026-12-25
2027-01-01 2027-01-18 2027-02-15 2027-03-26 2027-05-31 2027-06-18
2027-07-05 2027-09-06 2027-11-25 2027-12-24
2028-01-17 2028-02-21 2028-04-14 2028-05-29 2028-06-19 2028-07-04
2028-09-04 2028-11-23 2028-12-25
""".split())
EARLY = frozenset(date.fromisoformat(day) for day in (
    "2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24",
))


def regular_close(day):
    if day.year not in {2026, 2027, 2028} or day.weekday() >= 5 or day in CLOSED:
        return None
    return time(13) if day in EARLY else time(16)


def in_regular_session(instant):
    local = instant.astimezone(EASTERN)
    close = regular_close(local.date())
    return close is not None and time(9, 30) <= local.time() < close


@dataclass(frozen=True)
class MarketWindow:
    name: str
    start: datetime
    end: datetime
    trading_day: date


def market_window(instant):
    """US Robinhood equity coverage windows; individual eligibility is separate."""
    if instant.utcoffset() is None:
        raise ValueError("A market window requires a timezone-aware timestamp.")
    local = instant.astimezone(EASTERN)
    day, wall = local.date(), local.time()
    close = regular_close(day)
    previous, following = day - timedelta(days=1), day + timedelta(days=1)

    def bound(date_, hour):
        return datetime.combine(date_, hour, EASTERN)

    evening = time(20)
    if wall >= evening:
        if regular_close(following):
            return MarketWindow("overnight", bound(day, evening), bound(following, time(7)), following)
        return None
    if close is None:
        return None
    if wall < time(7):
        return MarketWindow("overnight", bound(previous, evening), bound(day, time(7)), day)
    if wall < time(9, 30):
        return MarketWindow("pre_market", bound(day, time(7)), bound(day, time(9, 30)), day)
    if wall < close:
        return MarketWindow("regular", bound(day, time(9, 30)), bound(day, close), day)
    extended_close = time(17) if close == time(13) else evening
    if wall < extended_close:
        return MarketWindow("after_hours", bound(day, close), bound(day, extended_close), day)
    return None
