"""HTTP proxy that lets Wealthfolio use BAMOSZ as a market-data provider.

Wealthfolio's *custom provider* (Settings -> Market Data -> Custom providers)
calls a URL template per asset - ``{ISIN}``, ``{FROM}``, ``{TO}`` are filled in -
and reads prices with JSONPath. Pointing it straight at BAMOSZ does not work
well (checked in wealthfolio/wealthfolio main, 2026-12-01):

* BAMOSZ only offers the whole history per fund; Wealthfolio does not filter
  rows to the requested range, so every sync would re-store years of prices;
* rows with a price but no parseable date are stamped "now";
* money-market funds' forward-dated prices would be stored as future quotes.

This proxy answers Wealthfolio's calls from a per-fund cache that is refreshed
only when BAMOSZ is expected to have new data (see `schedule`), returns just the
requested range, never returns future dates, and serves the last good data if
BAMOSZ is down.

Endpoints (all JSON):
  GET /health
  GET /v1/history/{ISIN}?from=YYYY-MM-DD&to=YYYY-MM-DD
        {"isin","name","currency","quotes":[{"date","close","volume","netFlow","nav"},...]}
        (oldest first). volume = units outstanding (nav / close); netFlow = net subscriptions
        minus redemptions in the fund currency; nav = nettó eszközérték. null when unknown.
  GET /v1/latest/{ISIN}      {"isin","name","currency","date","close","volume","netFlow","nav"}
  GET /v1/info/{ISIN}        fund information table
"""

from __future__ import annotations

import json
import logging
import re
import threading
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import schedule
from .client import BamoszClient, BamoszError, FundHistory, PricePoint, RobotsDisallowed, validate_isin

log = logging.getLogger("bamosz.proxy")


# 1: [date, price]; 2: [date, price, nav, net_flow]
CACHE_FORMAT = 2


def _s(v: Decimal | None) -> str | None:
    return None if v is None else str(v)


def _point(row: list) -> PricePoint:
    """Cache row [date, price, nav, net_flow]; files from before volume support have 2 fields."""
    dec = lambda v: None if v is None else Decimal(v)  # noqa: E731
    nav, flow = (row[2:4] + [None, None])[:2]
    return PricePoint(date.fromisoformat(row[0]), Decimal(row[1]), net_asset_value=dec(nav), net_flow=dec(flow))


@dataclass
class _Entry:
    hist: FundHistory
    fetched_at: float  # wall clock, persisted
    # Cache file layout; older layouts lack fields (e.g. NAV before 2), so such entries are refetched
    format: int = 0
    failed_at: float = 0.0  # last failed refresh (not persisted)


class FundCache:
    """Per-ISIN history cache, refreshed on the BAMOSZ publication schedule."""

    def __init__(self, client: BamoszClient, cache_dir: Path | None = None, recheck_seconds: int = 3600,
                 info_ttl_seconds: int = 86400):
        self.client = client
        self.cache_dir = cache_dir
        self.recheck_seconds = recheck_seconds
        self.info_ttl_seconds = info_ttl_seconds
        self._entries: dict[str, _Entry] = {}
        self._info: dict[str, tuple[float, dict]] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self.upstream_requests = 0
        if cache_dir:
            cache_dir.mkdir(parents=True, exist_ok=True)
            for f in cache_dir.glob("*.json"):
                try:
                    self._entries[f.stem] = self._load(f)
                except (OSError, ValueError, KeyError) as e:
                    log.warning("ignoring cache file %s: %s", f, e)

    # -- persistence ------------------------------------------------------
    @staticmethod
    def _load(f: Path) -> _Entry:
        d = json.loads(f.read_text())
        hist = FundHistory(isin=d["isin"], name=d.get("name", ""), series=d.get("series", ""),
                           currency=d.get("currency", ""),
                           prices=[_point(p) for p in d["prices"]])
        return _Entry(hist, d["fetched_at"], d.get("format", 1))

    def _save(self, e: _Entry) -> None:
        if not self.cache_dir:
            return
        h = e.hist
        f = self.cache_dir / f"{h.isin}.json"
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"isin": h.isin, "name": h.name, "series": h.series, "currency": h.currency,
                                   "format": e.format, "fetched_at": e.fetched_at,
                                   "prices": [[p.date.isoformat(), str(p.price), _s(p.net_asset_value),
                                               _s(p.net_flow)] for p in h.prices]}))
        tmp.replace(f)

    # -- lookup -----------------------------------------------------------
    def _lock_for(self, isin: str) -> threading.Lock:
        with self._guard:
            return self._locks.setdefault(isin, threading.Lock())

    def history(self, isin: str) -> FundHistory:
        isin = validate_isin(isin)
        with self._lock_for(isin):
            e = self._entries.get(isin)
            if e and not self._stale(e):
                return e.hist
            try:
                self.upstream_requests += 1
                hist = self.client.fetch_history(isin)
            except (BamoszError, OSError) as err:
                if e is None:
                    raise
                log.warning("%s: BAMOSZ failed (%s); serving cached data up to %s", isin, err, e.hist.last_date)
                e.fetched_at = e.failed_at = _now()  # don't hammer a failing upstream
                return e.hist
            e = _Entry(hist, _now(), CACHE_FORMAT)
            self._entries[isin] = e
            self._save(e)
            log.info("%s: refreshed from BAMOSZ, newest %s", isin, hist.last_date)
            return hist

    def _stale(self, e: _Entry) -> bool:
        if e.format < CACHE_FORMAT:
            # Written by an older version without some fields: refetch now instead of serving
            # nulls until the next publication (kept as fallback if BAMOSZ can't be reached;
            # after a failed attempt, retry once per recheck period)
            return _now() - e.failed_at >= self.recheck_seconds
        now = schedule.now_budapest()
        held = max((p.date for p in e.hist.prices if p.date <= now.date()), default=None)
        if not schedule.needs_fetch(held, now):
            return False
        # First request after the missing price became due: refresh right away.
        due_since = schedule.publication_time(schedule.expected_latest_date(now))
        if e.fetched_at < due_since.timestamp():
            return True
        # Due but the fund reports late: ask again at most once per recheck period.
        return now.timestamp() - e.fetched_at >= self.recheck_seconds

    def info(self, isin: str) -> dict:
        isin = validate_isin(isin)
        with self._lock_for(isin):
            hit = self._info.get(isin)
            if hit and _now() - hit[0] < self.info_ttl_seconds:
                return hit[1]
            self.upstream_requests += 1
            info = self.client.fetch_info(isin)
            self._info[isin] = (_now(), info)
            return info


def _now() -> float:
    return schedule.now_budapest().timestamp()


def _iso(s: str | None, name: str) -> date | None:
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        raise ValueError(f"{name} must be YYYY-MM-DD, got {s!r}") from None


def history_payload(hist: FundHistory, start: date | None, end: date | None, today: date,
                    pad_empty: bool = True) -> dict:
    end = min(end, today) if end else today  # never hand out forward-dated prices
    points = [p for p in hist.prices if (start is None or p.date >= start) and p.date <= end]
    if not points and pad_empty:
        # Weekends/holidays/not-yet-published days give an empty range, which
        # Wealthfolio logs as a provider error. Return the newest earlier price
        # instead: it is a quote Wealthfolio already has, so nothing changes.
        earlier = [p for p in hist.prices if p.date <= end]
        points = earlier[-1:]
    return {**_meta(hist), "quotes": [_quote(p) for p in points]}


def _quote(p: PricePoint) -> dict:
    # Every key is always present (null when unknown): Wealthfolio matches "$.quotes[*].volume" to
    # dates by position, and a missing key would shift later volumes onto the wrong days.
    return {
        "date": p.date.isoformat(),
        "close": float(p.price),
        # Units outstanding (nettó eszközérték / árfolyam): funds have no trading volume, and this is
        # the fund-size figure in Wealthfolio's unit-count sense (always positive, so never rejected)
        "volume": None if p.units_outstanding is None else int(p.units_outstanding),
        # Extras, not mapped in Wealthfolio: daily net subscriptions (fund currency, negative = net
        # redemptions) and the net asset value itself
        "netFlow": None if p.net_flow is None else float(p.net_flow),
        "nav": None if p.net_asset_value is None else float(p.net_asset_value),
    }


def _meta(hist: FundHistory) -> dict:
    # leave currency out when unknown: Wealthfolio then uses the asset's own currency
    d = {"isin": hist.isin, "name": hist.name}
    if hist.currency:
        d["currency"] = hist.currency
    return d


class _Handler(BaseHTTPRequestHandler):
    server_version = "bamosz-proxy/1.0"
    cache: FundCache
    allowed: set[str] | None
    pad_empty: bool

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def _json(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        u = urlparse(self.path)
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        if u.path in ("/health", "/healthz"):
            return self._json(200, {"ok": True, "upstream_requests": self.cache.upstream_requests,
                                    "expected_latest": schedule.expected_latest_date().isoformat()})
        m = re.fullmatch(r"/v1/(history|latest|info)/([A-Za-z0-9]{12})", u.path)
        if not m:
            return self._json(404, {"error": "not found"})
        kind, isin = m[1], m[2].upper()
        try:
            isin = validate_isin(isin)
            if self.allowed is not None and isin not in self.allowed:
                return self._json(403, {"error": f"{isin} is not in BAMOSZ_ALLOWED_ISINS"})
            if kind == "info":
                return self._json(200, self.cache.info(isin))
            hist = self.cache.history(isin)
            today = schedule.now_budapest().date()
            if kind == "history":
                start, end = _iso(q.get("from"), "from"), _iso(q.get("to"), "to")
                return self._json(200, history_payload(hist, start, end, today, self.pad_empty))
            latest = [p for p in hist.prices if p.date <= today]
            if not latest:
                return self._json(404, {"error": f"no prices for {isin}"})
            p = latest[-1]
            return self._json(200, {**_meta(hist), **_quote(p)})
        except ValueError as e:
            return self._json(400, {"error": str(e)})
        except RobotsDisallowed as e:
            return self._json(503, {"error": str(e)})
        except BamoszError as e:
            code = 404 if "no price table" in str(e) else 502
            return self._json(code, {"error": str(e)})
        except Exception as e:  # keep the server alive, tell the caller
            log.exception("%s %s", kind, isin)
            return self._json(500, {"error": f"{type(e).__name__}: {e}"})


def make_server(host: str, port: int, cache: FundCache, allowed: set[str] | None = None,
                pad_empty: bool = True) -> ThreadingHTTPServer:
    handler = type("Handler", (_Handler,), {"cache": cache, "allowed": allowed, "pad_empty": pad_empty})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


# -- Wealthfolio custom provider definition ----------------------------------

def provider_definition(proxy_url: str, code: str = "bamosz") -> dict:
    """Body for POST /api/v1/custom-providers (Wealthfolio NewCustomProvider)."""
    base = proxy_url.rstrip("/")
    common = {"format": "json", "method": "GET", "dateFormat": "%Y-%m-%d",
              "dateTimezone": "Europe/Budapest", "currencyPath": "$.currency"}
    return {
        "code": code,
        "name": "BAMOSZ",
        "description": "Hungarian investment fund prices from bamosz.hu via bamosz-scraper proxy",
        "priority": 50,
        # only assets assigned to this provider use it; otherwise every ISIN would be tried here
        "useAsFallback": False,
        "sources": [
            {**common, "kind": "historical", "url": f"{base}/v1/history/{{ISIN}}?from={{FROM}}&to={{TO}}",
             "pricePath": "$.quotes[*].close", "datePath": "$.quotes[*].date",
             "volumePath": "$.quotes[*].volume"},
            {**common, "kind": "latest", "url": f"{base}/v1/latest/{{ISIN}}",
             "pricePath": "$.close", "datePath": "$.date", "volumePath": "$.volume"},
        ],
    }
