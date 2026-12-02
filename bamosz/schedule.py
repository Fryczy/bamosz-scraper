"""When does BAMOSZ have new prices?

Observed from two years of timestamped fetches by independent public scrapers
(GitHub repos havasd/pp-data and lacisz491/bamosz-proxy):

* The price for business day T appears on the *next Hungarian business day*
  (T+1), in the afternoon. At ~16:30 Budapest time T's price was present; in
  runs between 00:00 and 04:30 on T+1 it never was. Friday's price arrives on
  Monday; holidays and bridge days (e.g. 23 Oct) push it further.
* Occasionally a fund reports a day later (T+2) - the legal deadline is the
  second business day, 18:00.
* Some money-market funds publish *ahead*: on Friday the site already shows
  Monday's price. Those dates are in the future relative to today.

So "today" is never available, and the cheapest correct strategy is: run once
per business day after PUBLISH_TIME, ask only for funds whose cached last date
is older than the expected one, and catch T+2 stragglers on the next run.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Europe/Budapest")
PUBLISH_TIME = time(17, 0)  # observed ~16:30; one-off margin

try:
    import holidays as _holidays
except ImportError:  # weekends-only fallback
    _holidays = None

_cache: dict[int, set[date]] = {}


def _hu_holidays(year: int) -> set[date]:
    if year not in _cache:
        _cache[year] = set(_holidays.HU(years=year).keys()) if _holidays else set()
    return _cache[year]


def is_business_day(d: date) -> bool:
    return d.weekday() < 5 and d not in _hu_holidays(d.year)


def previous_business_day(d: date) -> date:
    d -= timedelta(days=1)
    while not is_business_day(d):
        d -= timedelta(days=1)
    return d


def next_business_day(d: date) -> date:
    d += timedelta(days=1)
    while not is_business_day(d):
        d += timedelta(days=1)
    return d


def now_budapest() -> datetime:
    return datetime.now(TZ)


def expected_latest_date(now: datetime | None = None) -> date:
    """Newest price date that should normally be on the site at `now`."""
    now = (now or now_budapest()).astimezone(TZ)
    today = now.date()
    if is_business_day(today) and now.time() >= PUBLISH_TIME:
        return previous_business_day(today)
    # before today's publication (or on a non-business day): what the last
    # publication brought
    last_pub_day = today if not is_business_day(today) else previous_business_day(today)
    if not is_business_day(last_pub_day):
        last_pub_day = previous_business_day(last_pub_day)
    return previous_business_day(last_pub_day)


def needs_fetch(cached_last: date | None, now: datetime | None = None) -> bool:
    """True if the site is expected to have newer data than we already hold."""
    return cached_last is None or cached_last < expected_latest_date(now)


def next_publication(now: datetime | None = None) -> datetime:
    """Next moment new prices are expected (for schedulers)."""
    now = (now or now_budapest()).astimezone(TZ)
    d = now.date()
    if not (is_business_day(d) and now.time() < PUBLISH_TIME):
        d = next_business_day(d)
    return datetime.combine(d, PUBLISH_TIME, TZ)


def publication_time(price_date: date) -> datetime:
    """Moment the price for `price_date` is expected on the site (next business day, PUBLISH_TIME)."""
    return datetime.combine(next_business_day(price_date), PUBLISH_TIME, TZ)
