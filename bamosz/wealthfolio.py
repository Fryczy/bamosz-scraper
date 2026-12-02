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
            "volume": 0,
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
        if self._logged_in or self.token or not self.password:
            return
        self._call("POST", "/auth/login", {"password": self.password})
        self._logged_in = True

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
