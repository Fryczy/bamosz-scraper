"""Fetch and parse fund data from www.bamosz.hu.

Two sources on the site are used:

* ``POST /bamosz-public-alapoldal-portlet/kuka.download`` with ``isin`` and
  ``separator`` returns the fund's *complete* price history as delimited text
  (the same file as the "Letöltés" button on the fund page). One request per
  fund gives every available day, so time frames are cut locally.
  Layout: a few ``"label:","value"`` metadata lines, then a table whose header
  starts with ``Dátum``/``Árfolyam``; rows newest first, dates ``YYYY/MM/DD``,
  decimal comma, Windows-1250 text. Days without a published price have an
  empty price cell.
* ``GET /alapoldal?isin=...`` is the HTML fund page with the "Főbb információk"
  table (name, manager, category, risk indicator, launch date, ...).
"""

from __future__ import annotations

import csv
import html
import io
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation

BASE_URL = "https://www.bamosz.hu"
DOWNLOAD_PATH = "/bamosz-public-alapoldal-portlet/kuka.download"
FUND_PAGE_PATH = "/alapoldal"
ROBOTS_TTL = 24 * 3600  # re-read robots.txt daily in long-running processes
USER_AGENT = "bamosz-wealthfolio/1.0 (+personal portfolio sync; one request per fund per day)"

ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")
_DATE_RE = re.compile(r"^(\d{4})[/.\-](\d{2})[/.\-](\d{2})\.?$")

# Labels of the "Főbb információk" table on the fund page -> output keys.
INFO_LABELS = {
    "Alap neve": "name",
    "Befektetési sorozat megjelölése": "series",
    "ISIN": "isin",
    "Befektetési jegy devizaneme": "currency",
    "Alap nettó eszköz értéke": "net_asset_value",
    "Árfolyam": "price",
    "Dátum": "price_date",
    "Kategória": "category",
    "Földrajzi kitettség": "geographic_exposure",
    "Devizális kitettség": "currency_exposure",
    "Egyéb jellemző kitettség": "other_exposure",
    "ESG besorolás": "esg_classification",
    "Hozam/kockázat mutató": "risk_indicator",
    "Bef. politika rövid leírása": "investment_policy",
    "Forgalmazás módja": "distribution",
    "Jogszabályi típus": "legal_type",
    "Alap indulási dátuma": "launch_date",
    "Alapkezelő": "fund_manager",
    "Letétkezelő": "custodian",
}


class BamoszError(RuntimeError):
    pass


class RobotsDisallowed(BamoszError):
    pass


@dataclass
class PricePoint:
    date: date
    price: Decimal
    net_asset_value: Decimal | None = None
    dividend: Decimal | None = None
    # Net subscriptions minus redemptions that day, in the fund currency (negative = outflow).
    # From BAMOSZ's "Napi bef. jegy forgalom" column, or derived from NAV and price.
    net_flow: Decimal | None = None

    @property
    def units_outstanding(self) -> Decimal | None:
        """Fund units (investment shares) in issue that day: net asset value / unit price.
        Used as the quote's volume in Wealthfolio."""
        if self.net_asset_value is None or self.net_asset_value <= 0:
            return None
        return (self.net_asset_value / self.price).quantize(Decimal(1))


@dataclass
class FundHistory:
    isin: str
    name: str = ""
    series: str = ""
    currency: str = ""
    metadata: dict[str, str] = field(default_factory=dict)
    prices: list[PricePoint] = field(default_factory=list)  # oldest first

    @property
    def first_date(self) -> date | None:
        return self.prices[0].date if self.prices else None

    @property
    def last_date(self) -> date | None:
        return self.prices[-1].date if self.prices else None

    def between(self, start: date | None = None, end: date | None = None) -> list[PricePoint]:
        return [p for p in self.prices if (start is None or p.date >= start) and (end is None or p.date <= end)]


def validate_isin(isin: str) -> str:
    isin = isin.strip().upper()
    if not ISIN_RE.match(isin):
        raise ValueError(f"not an ISIN: {isin!r}")
    # Luhn check over the letter-expanded code
    digits = "".join(str(int(c, 36)) for c in isin)
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n *= 2
            n = n - 9 if n > 9 else n
        total += n
    if total % 10:
        raise ValueError(f"ISIN check digit wrong: {isin}")
    return isin


def _decimal(text: str) -> Decimal | None:
    text = text.strip().replace("\xa0", "").replace(" ", "")
    if not text or text == "-":
        return None
    try:
        return Decimal(text.replace(",", "."))
    except InvalidOperation:
        return None


def _parse_date(text: str) -> date | None:
    m = _DATE_RE.match(text.strip())
    return date(int(m[1]), int(m[2]), int(m[3])) if m else None


def decode(raw: bytes) -> str:
    """The export is Windows-1250; fall back to UTF-8 if the site ever switches."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1250", errors="replace")


def _derive_net_flows(prices: list[PricePoint]) -> None:
    """Fill net_flow where BAMOSZ gave none, the way BAMOSZ computes it: from the change in units
    outstanding (NAV / price) between consecutive published days, valued at the later price.
    Working in units keeps dividend days right (a payout lowers NAV and price, not units)."""
    for prev, cur in zip(prices, prices[1:]):
        if cur.net_flow is None and prev.net_asset_value and cur.net_asset_value:
            units = cur.net_asset_value / cur.price - prev.net_asset_value / prev.price
            cur.net_flow = (units * cur.price).quantize(Decimal(1))


def parse_history_csv(text: str, isin: str) -> FundHistory:
    """Parse the kuka.download export (any of the three separators)."""
    sample = "\n".join(text.splitlines()[:20])
    delimiter = "\t" if "\t" in sample else (";" if sample.count(";") > sample.count(",") else ",")
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))

    hist = FundHistory(isin=isin)
    header_idx = None
    for n, row in enumerate(rows):
        cells = [c.strip() for c in row]
        if len(cells) >= 2 and cells[0].lower().startswith("dátum") and cells[1].lower().startswith("árfolyam"):
            header_idx = n
            break
        if len(cells) >= 2 and cells[0]:
            hist.metadata[cells[0].rstrip(":").strip()] = cells[1]
    if header_idx is None:
        # Some variants have no header; accept rows that look like data.
        header = ["Dátum", "Árfolyam"]
        body = rows
    else:
        header = [c.strip().lower() for c in rows[header_idx]]
        body = rows[header_idx + 1:]

    def col(prefix: str) -> int | None:
        for i, h in enumerate(header):
            if h.lower().startswith(prefix):
                return i
        return None

    nav_i, div_i = col("nettó eszközérték") or col("neé"), col("kifizetett hozam")
    # "Napi bef. jegy forgalom" (amount); not "... forgalom vált." (its change)
    flow_i = next((i for i, h in enumerate(header)
                   if h.startswith("napi bef") and "forgalom" in h and "vált" not in h), None)
    by_date: dict[date, PricePoint] = {}
    for row in body:
        if len(row) < 2:
            continue
        d = _parse_date(row[0])
        price = _decimal(row[1]) if d else None
        if d is None or price is None or price <= 0:
            continue  # metadata line or no price published that day
        by_date[d] = PricePoint(
            date=d,
            price=price,
            net_asset_value=_decimal(row[nav_i]) if nav_i is not None and nav_i < len(row) else None,
            dividend=_decimal(row[div_i]) if div_i is not None and div_i < len(row) else None,
            net_flow=_decimal(row[flow_i]) if flow_i is not None and flow_i < len(row) else None,
        )

    if not by_date and header_idx is None:
        raise BamoszError(f"{isin}: response contains no price table (unknown ISIN or changed layout?)")

    hist.prices = [by_date[d] for d in sorted(by_date)]
    _derive_net_flows(hist.prices)
    hist.name = hist.metadata.get("Alap neve", "")
    hist.series = hist.metadata.get("Befektetési sorozat megjelölése", "")
    hist.currency = hist.metadata.get("Befektetési jegy devizaneme", "").strip().upper()
    return hist


def parse_info_html(page: str) -> dict[str, str]:
    """Pull label/value pairs of the 'Főbb információk' table out of the fund page.

    Works on the visible text of consecutive table cells, so it does not depend
    on the portal's generated element ids.
    """
    # Cells in document order, tags stripped
    cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", page, flags=re.S | re.I)
    texts = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip() for c in cells]
    info: dict[str, str] = {}
    for i, t in enumerate(texts[:-1]):
        label = t.rstrip(":").strip()
        key = INFO_LABELS.get(label)
        if key and key not in info:
            info[key] = texts[i + 1]
    return info


class BamoszClient:
    def __init__(self, base_url: str = BASE_URL, timeout: float = 60, respect_robots: bool = True,
                 pause_seconds: float = 2.0):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.respect_robots = respect_robots
        self.pause_seconds = pause_seconds
        self._robots: urllib.robotparser.RobotFileParser | None = None
        self._robots_at = 0.0
        self._last_request = 0.0
        # one request at a time across threads (the proxy serves concurrent clients)
        self._lock = threading.Lock()

    # -- plumbing ---------------------------------------------------------
    def _check_robots(self, path: str) -> None:
        if not self.respect_robots:
            return
        if self._robots is None or time.monotonic() - self._robots_at > ROBOTS_TTL:
            rp = urllib.robotparser.RobotFileParser()
            try:
                req = urllib.request.Request(self.base_url + "/robots.txt", headers={"User-Agent": USER_AGENT})
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    rp.parse(decode(r.read()).splitlines())
            except urllib.error.HTTPError as e:
                # 4xx = no robots.txt = everything allowed (RFC 9309); 5xx = assume disallowed
                rp.parse([] if 400 <= e.code < 500 else ["User-agent: *", "Disallow: /"])
            except urllib.error.URLError:
                rp.parse([])
            self._robots = rp
            self._robots_at = time.monotonic()
        if not self._robots.can_fetch(USER_AGENT, self.base_url + path):
            raise RobotsDisallowed(f"robots.txt of {self.base_url} disallows {path}; not fetching")

    def _request(self, path: str, data: dict[str, str] | None = None, query: dict[str, str] | None = None) -> bytes:
        with self._lock:
            return self._request_locked(path, data, query)

    def _request_locked(self, path: str, data: dict[str, str] | None, query: dict[str, str] | None) -> bytes:
        self._check_robots(path)
        wait = self.pause_seconds - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        url = self.base_url + path + ("?" + urllib.parse.urlencode(query) if query else "")
        body = urllib.parse.urlencode(data).encode() if data is not None else None
        headers = {"User-Agent": USER_AGENT, "Accept": "text/csv,text/plain,text/html;q=0.9,*/*;q=0.5"}
        if body is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(url, data=body, headers=headers)
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    self._last_request = time.monotonic()
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code < 500 and e.code != 429:
                    raise BamoszError(f"{url}: HTTP {e.code}") from e
                last_err = e
            except urllib.error.URLError as e:
                last_err = e
            time.sleep(5 * (attempt + 1))
        raise BamoszError(f"{url}: {last_err}")

    # -- public API -------------------------------------------------------
    def fetch_history(self, isin: str) -> FundHistory:
        isin = validate_isin(isin)
        raw = self._request(DOWNLOAD_PATH, data={"isin": isin, "separator": "tab"})
        return parse_history_csv(decode(raw), isin)

    def fetch_info(self, isin: str) -> dict[str, str]:
        isin = validate_isin(isin)
        info = parse_info_html(decode(self._request(FUND_PAGE_PATH, query={"isin": isin})))
        info.setdefault("isin", isin)
        info["url"] = f"{self.base_url}{FUND_PAGE_PATH}?isin={isin}"
        return info


def history_to_dict(h: FundHistory) -> dict:
    d = asdict(h)
    d["prices"] = [
        {k: (str(v) if isinstance(v, Decimal) else v.isoformat() if isinstance(v, date) else v)
         for k, v in asdict(p).items()}
        for p in h.prices
    ]
    return d
