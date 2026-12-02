"""Wealthfolio output formats and push.

Wealthfolio (v3.x, checked against wealthfolio/wealthfolio main on 2026-12-01)
takes manual quotes in two ways:

* UI: Settings -> Market Data -> Import -> a **CSV** file with the header
  ``symbol,date,open,high,low,close,volume,currency`` (``symbol``, ``date``,
  ``close`` required; decimal point; ``currency`` defaults to USD if absent).
  ``symbol`` may be the asset id, the asset's symbol or ``SYMBOL.SUFFIX``.
* API (self-hosted server): ``POST /api/v1/market-data/quotes/import`` with
  **JSON** ``{"quotes": [QuoteImport...], "overwriteExisting": bool}``.
  There ``symbol`` must already be the asset *id*, so `push()` first calls
  ``POST /api/v1/market-data/quotes/check`` (which maps symbols to asset ids,
  exactly as the UI does) and imports what it returns.
"""

from __future__ import annotations

import csv
import http.cookiejar
import io
import json
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Iterable

from .client import FundHistory, PricePoint


def _num(d: Decimal) -> float:
    return float(d)


def quote_rows(hist: FundHistory, points: Iterable[PricePoint], symbol: str | None = None) -> list[dict]:
    sym = symbol or hist.isin
    cur = hist.currency or "HUF"
    return [
        {
            "symbol": sym,
            "date": p.date.isoformat(),
            "open": _num(p.price),
            "high": _num(p.price),
            "low": _num(p.price),
            "close": _num(p.price),
            # units outstanding (nettó eszközérték / árfolyam); 0 when BAMOSZ gave no NAV
            "volume": int(p.units_outstanding) if p.units_outstanding is not None else 0,
            "currency": cur,
        }
        for p in points
    ]


def to_import_json(rows: list[dict], overwrite: bool = False) -> dict:
    """Body for POST /api/v1/market-data/quotes/import (and /check-resolved)."""
    return {
        "quotes": [{**r, "validationStatus": "valid"} for r in rows],
        "overwriteExisting": overwrite,
    }


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=["symbol", "date", "open", "high", "low", "close", "volume", "currency"],
                       lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({**r, **{k: format(Decimal(str(r[k])), "f") for k in ("open", "high", "low", "close")}})
    return buf.getvalue()


class WealthfolioError(RuntimeError):
    pass


@dataclass
class WealthfolioServer:
    url: str  # e.g. http://wealthfolio:8088
    password: str | None = None  # WF_AUTH_PASSWORD (session login)
    token: str | None = None  # bearer token instead of password
    timeout: float = 60

    def __post_init__(self):
        self.url = self.url.rstrip("/")
        self._jar = http.cookiejar.CookieJar()
        self._opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self._jar))
        self._logged_in = False

    def _call(self, method: str, path: str, payload=None):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(self.url + "/api/v1" + path, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=self.timeout) as r:
                body = r.read()
                return json.loads(body) if body else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:500]
            raise WealthfolioError(f"{method} {path}: HTTP {e.code} {detail}") from e

    def login(self) -> None:
        """Password login. The session token arrives as the `wf_session` cookie; it is reused as a
        Bearer token (the server accepts both), because with WF_COOKIE_SECURE=true a client on
        plain HTTP (e.g. container to container) would never send the cookie back."""
        if self._logged_in or self.token or not self.password:
            return
        req = urllib.request.Request(self.url + "/api/v1/auth/login",
                                     data=json.dumps({"password": self.password}).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                cookies = r.headers.get_all("Set-Cookie") or []
        except urllib.error.HTTPError as e:
            raise WealthfolioError(f"login: HTTP {e.code} {e.read().decode(errors='replace')[:200]}") from e
        for c in cookies:
            name, _, rest = c.partition("=")
            if name.strip() == "wf_session":
                self.token = rest.split(";", 1)[0].strip()
        if not self.token:
            raise WealthfolioError("login: no wf_session cookie in the response")
        self._logged_in = True

    def register_provider(self, definition: dict) -> str:
        """Create or update a custom market-data provider. Returns 'created' or 'updated'."""
        self.login()
        code = definition["code"]
        existing = self._call("GET", "/custom-providers") or []
        if any(s.get("providerId") == code for p in existing for s in p.get("sources", [])):
            update = {k: definition[k] for k in ("name", "description", "priority", "useAsFallback", "sources")}
            self._call("PUT", f"/custom-providers/{code}", update)
            return "updated"
        self._call("POST", "/custom-providers", definition)
        return "created"

    def test_source(self, source: dict, isin: str, currency: str = "HUF") -> dict:
        """Run Wealthfolio's own source test (it fetches the proxy from the Wealthfolio server)."""
        self.login()
        keys = ("format", "url", "pricePath", "datePath", "dateFormat", "currencyPath", "method", "dateTimezone")
        req = {k: source[k] for k in keys if k in source}
        today = date.today()
        req.update(symbol=isin, isin=isin, currency=currency,
                   **{"from": (today - timedelta(days=14)).isoformat(), "to": today.isoformat()})
        return self._call("POST", "/custom-providers/test-source", req)

    def import_quotes(self, rows: list[dict], overwrite: bool = False) -> dict:
        """Resolve symbols via /check, then import. Returns a summary."""
        if not rows:
            return {"imported": 0, "skipped": 0, "errors": []}
        self.login()
        content = to_csv(rows).encode()
        checked = self._call("POST", "/market-data/quotes/check",
                             {"content": list(content), "hasHeaderRow": True})
        importable, errors = [], []
        for q in checked:
            kind, msg = _status(q.get("validationStatus"))
            if kind == "error":
                errors.append(f"{q.get('displaySymbol') or q.get('symbol')} {q.get('date')}: {msg}")
            else:
                importable.append({**q, "validationStatus": "valid"})
        result = self._call("POST", "/market-data/quotes/import",
                            {"quotes": importable, "overwriteExisting": overwrite}) if importable else []
        imported = sum(1 for q in result or [] if _status(q.get("validationStatus"))[0] == "valid")
        return {"imported": imported, "already_present": len(importable) - imported, "errors": errors}


def _status(raw) -> tuple[str, str | None]:
    """Rust ImportValidationStatus is serde externally tagged:
    "valid" | {"warning": msg} | {"error": msg}."""
    if isinstance(raw, str):
        return raw.lower(), None
    if isinstance(raw, dict) and raw:
        k, v = next(iter(raw.items()))
        return k.lower(), v
    return "valid", None
