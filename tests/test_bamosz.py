"""Offline tests: fake BAMOSZ + fake Wealthfolio over real HTTP. Fixture data is synthetic."""

import json
import pathlib
import threading
from datetime import date, datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from bamosz import cli, schedule
from bamosz.client import BamoszClient, RobotsDisallowed, parse_history_csv, parse_info_html, validate_isin
from bamosz.wealthfolio import WealthfolioServer, quote_rows, to_csv, to_import_json

ISIN = "HU0000702709"

# Layout as documented by independent parsers of the real export (metadata lines,
# Dátum/Árfolyam header, newest first, YYYY/MM/DD, decimal comma, cp1250).
CSV = "\t".join(['"Letöltés időpontja"', '"2026.12.01. 18:00"']) + "\n" + "\n".join(
    "\t".join(f'"{c}"' for c in row) for row in [
        ["Alap neve:", "SYNTHETIC Hosszú Kötvény Alap"],
        ["Befektetési sorozat megjelölése:", "A sorozat"],
        ["Befektetési jegy devizaneme:", "HUF"],
        [],
        ["Dátum", "Árfolyam", "Nettó eszközérték", "Kifizetett hozam", "Napi bef. jegy forgalom"],
        ["2026/12/02", "10,470000", "25 300 000 000", "", ""],   # forward-dated (money-market style)
        ["2026/11/30", "10,463348", "25 223 387 400", "", "-13113178"],
        ["2026/11/27", "10,451000", "25 100 000 000", "", ""],
        ["2026/11/26", "", "", "", ""],                            # no price that day
        ["2026/11/25", "10,440001", "25 000 000 000", "0,12", ""],
    ]) + "\n"

PAGE = """<html><body><table class="dataTable2">
<tr><td>Alap neve:</td><td><b>SYNTHETIC Hosszú Kötvény Alap</b></td></tr>
<tr><td>ISIN:</td><td>HU0000702709</td></tr>
<tr><td>Befektetési jegy devizaneme:</td><td>HUF</td></tr>
<tr><td>Hozam/kockázat mutató:</td><td>3</td></tr>
<tr><td>Alap indulási dátuma:</td><td>1997.02.03.</td></tr>
<tr><td>Alapkezelő:</td><td>SYNTHETIC Alapkezelő Zrt.</td></tr>
</table></body></html>"""


class FakeBamosz(BaseHTTPRequestHandler):
    robots = "User-agent: *\nDisallow: /web/guest/\n"
    posts: list = []

    def log_message(self, *a):
        pass

    def _send(self, code, body: bytes, ctype="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/robots.txt":
            return self._send(200, self.robots.encode())
        if u.path == "/alapoldal" and parse_qs(u.query).get("isin") == [ISIN]:
            return self._send(200, PAGE.encode("cp1250"), "text/html; charset=windows-1250")
        self._send(404, b"")

    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        FakeBamosz.posts.append(form)
        if self.path == "/bamosz-public-alapoldal-portlet/kuka.download" and form.get("isin") == [ISIN]:
            return self._send(200, CSV.encode("cp1250"), "text/csv")
        self._send(200, b"")  # unknown ISIN: empty file


class FakeWealthfolio(BaseHTTPRequestHandler):
    """Mimics apps/server market-data quotes check/import + auth/login."""
    assets = {"MBH-HHK": "asset-uuid-1"}  # display symbol -> asset id
    store: dict = {}
    cookie_ok = False

    def log_message(self, *a):
        pass

    def _json(self, code, obj, extra=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    providers: dict = {}

    def _authed(self):
        return (self.headers.get("Authorization") == "Bearer abc"
                or "wf_session=abc" in (self.headers.get("Cookie") or ""))

    def do_GET(self):
        if not self._authed():
            return self._json(401, {"error": "unauthorized"})
        if self.path == "/api/v1/custom-providers":
            return self._json(200, [{"id": "uuid-" + c, "name": p["name"],
                                     "sources": [{**s, "providerId": c} for s in p["sources"]]}
                                    for c, p in self.providers.items()])
        self._json(404, {})

    def do_PUT(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        code = self.path.rsplit("/", 1)[-1]
        if not self._authed() or code not in self.providers:
            return self._json(404, {})
        self.providers[code].update(payload)
        self._json(200, {})

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/v1/custom-providers" and self._authed():
            assert payload["code"] not in self.providers
            self.providers[payload["code"]] = payload
            return self._json(200, {"id": "uuid"})
        if self.path == "/api/v1/custom-providers/test-source" and self._authed():
            # emulate Wealthfolio: fetch the URL template from the server side
            import urllib.request
            url = payload["url"].replace("{ISIN}", payload["isin"]).replace("{FROM}", payload["from"]) \
                .replace("{TO}", payload["to"])
            body = json.loads(urllib.request.urlopen(url).read())
            q = body["quotes"][-1] if "quotes" in body else body
            return self._json(200, {"success": True, "price": q["close"], "date": q["date"]})
        if self.path == "/api/v1/auth/login":
            if payload["password"] != "secret":
                return self._json(401, {"error": "bad"})
            return self._json(200, {"authenticated": True}, {"Set-Cookie": "wf_session=abc; HttpOnly; SameSite=Lax; Path=/api; Max-Age=3600; Secure"})
        if not self._authed():
            return self._json(401, {"error": "unauthorized"})
        if self.path == "/api/v1/market-data/quotes/check":
            lines = bytes(payload["content"]).decode().splitlines()
            head = lines[0].split(",")
            out = []
            for line in lines[1:]:
                r = dict(zip(head, line.split(",")))
                q = {**r, "close": float(r["close"]), "displaySymbol": None, "validationStatus": "valid"}
                if r["symbol"].lower() in {k.lower() for k in self.assets}:
                    q["symbol"] = self.assets[r["symbol"]]
                    q["displaySymbol"] = r["symbol"]
                else:
                    q["validationStatus"] = {"error": f"Asset not found: '{r['symbol']}'"}
                    q["errorMessage"] = f"Asset not found: '{r['symbol']}'"
                out.append(q)
            return self._json(200, out)
        if self.path == "/api/v1/market-data/quotes/import":
            out = []
            for q in payload["quotes"]:
                key = (q["symbol"], q["date"])
                if key in self.store and not payload["overwriteExisting"]:
                    q["validationStatus"] = {"warning": "Quote already exists"}
                else:
                    self.store[key] = q["close"]
                    q["validationStatus"] = "valid"
                out.append(q)
            return self._json(200, out)
        self._json(404, {})


@pytest.fixture
def servers():
    started = []
    for h in (FakeBamosz, FakeWealthfolio):
        s = ThreadingHTTPServer(("127.0.0.1", 0), h)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        started.append(s)
    FakeWealthfolio.store = {}
    FakeWealthfolio.providers = {}
    FakeBamosz.posts = []
    FakeBamosz.robots = "User-agent: *\nDisallow: /web/guest/\n"
    yield [f"http://127.0.0.1:{s.server_address[1]}" for s in started]
    for s in started:
        s.shutdown()


@pytest.fixture
def patch_base(servers, monkeypatch):
    bamosz_url, _ = servers
    orig = BamoszClient.__init__

    def init(self, base_url=None, **kw):
        kw["pause_seconds"] = 0
        orig(self, bamosz_url, **kw)
    monkeypatch.setattr(BamoszClient, "__init__", init)
    return servers


# -- parsing ---------------------------------------------------------------

def test_isin_validation():
    assert validate_isin(" hu0000702709 ") == ISIN
    with pytest.raises(ValueError):
        validate_isin("HU0000702708")  # bad check digit


def test_parse_history():
    h = parse_history_csv(CSV, ISIN)
    assert (h.name, h.series, h.currency) == ("SYNTHETIC Hosszú Kötvény Alap", "A sorozat", "HUF")
    assert [p.date for p in h.prices] == [date(2026, 11, 25), date(2026, 11, 27), date(2026, 11, 30),
                                          date(2026, 12, 2)]
    assert str(h.prices[2].price) == "10.463348"
    assert str(h.prices[2].net_asset_value) == "25223387400"
    assert str(h.prices[0].dividend) == "0.12"
    assert [p.date for p in h.between(date(2026, 11, 26), date(2026, 11, 30))] == [date(2026, 11, 27),
                                                                                   date(2026, 11, 30)]


def test_parse_semicolon_variant():
    h = parse_history_csv(CSV.replace("\t", ";"), ISIN)
    assert len(h.prices) == 4


def test_parse_info():
    info = parse_info_html(PAGE)
    assert info["name"] == "SYNTHETIC Hosszú Kötvény Alap"
    assert info["risk_indicator"] == "3" and info["launch_date"] == "1997.02.03."


# -- Wealthfolio formats ----------------------------------------------------

def test_wealthfolio_formats():
    h = parse_history_csv(CSV, ISIN)
    rows = quote_rows(h, h.prices[:1], "MBH-HHK")
    body = to_import_json(rows)
    assert body == {"overwriteExisting": False, "quotes": [{
        "symbol": "MBH-HHK", "date": "2026-11-25", "open": 10.440001, "high": 10.440001, "low": 10.440001,
        "close": 10.440001, "volume": 2394635786, "currency": "HUF", "validationStatus": "valid"}]}
    assert to_csv(rows) == ("symbol,date,open,high,low,close,volume,currency\n"
                            "MBH-HHK,2026-11-25,10.440001,10.440001,10.440001,10.440001,2394635786,HUF\n")


# -- schedule ---------------------------------------------------------------

def bp(*a):
    return datetime(*a, tzinfo=schedule.TZ)


@pytest.mark.parametrize("now, expected", [
    (bp(2026, 12, 1, 18, 0), date(2026, 11, 30)),   # Tue evening -> Mon
    (bp(2026, 12, 1, 9, 0), date(2026, 11, 27)),    # Tue morning -> Fri (published Mon)
    (bp(2026, 11, 28, 12, 0), date(2026, 11, 26)),  # Sat -> Thu (Fri's price comes Mon)
    (bp(2026, 11, 30, 18, 0), date(2026, 11, 27)),  # Mon evening -> Fri
    (bp(2026, 10, 26, 18, 0), date(2026, 10, 22)),  # after 23 Oct holiday -> Thu
    (bp(2026, 12, 28, 18, 0), date(2026, 12, 23)),  # after Christmas
])
def test_expected_latest(now, expected):
    assert schedule.expected_latest_date(now) == expected


def test_next_publication():
    assert schedule.next_publication(bp(2026, 11, 27, 18, 0)) == bp(2026, 11, 30, 17, 0)
    assert schedule.next_publication(bp(2026, 12, 2, 8, 0)) == bp(2026, 12, 2, 17, 0)


# -- end to end over HTTP ---------------------------------------------------

def test_history_cli_time_frame(patch_base, tmp_path, monkeypatch):
    monkeypatch.setattr(schedule, "now_budapest", lambda: bp(2026, 12, 1, 18, 0))
    out = tmp_path / "h.json"
    assert cli.main(["history", ISIN, "--from", "2026-11-26", "--to", "2026-12-31", "-o", str(out)]) == 0
    dates = [q["date"] for q in json.loads(out.read_text())["quotes"]]
    assert dates == ["2026-11-27", "2026-11-30"]  # forward-dated 12-02 dropped
    assert cli.main(["history", ISIN, "--all", "--include-future", "--format", "csv", "-o", str(out)]) == 0
    assert out.read_text().count("\n") == 5


def test_info_cli(patch_base, tmp_path):
    out = tmp_path / "i.json"
    assert cli.main(["info", ISIN, "--with-history-summary", "-o", str(out)]) == 0
    info = json.loads(out.read_text())
    assert info["fund_manager"] == "SYNTHETIC Alapkezelő Zrt."
    assert info["history_first_date"] == "2026-11-25" and info["history_points"] == 4


def test_robots_respected(patch_base):
    FakeBamosz.robots = "User-agent: *\nDisallow: /\n"
    with pytest.raises(RobotsDisallowed):
        BamoszClient().fetch_history(ISIN)
    assert FakeBamosz.posts == []


def test_unknown_isin(patch_base):
    from bamosz.client import BamoszError
    with pytest.raises(BamoszError):
        BamoszClient().fetch_history("HU0000713821")


def test_sync_push_and_skip(patch_base, tmp_path, monkeypatch):
    _, wf_url = patch_base
    monkeypatch.setenv("WF_PASSWORD", "secret")
    args = ["sync", f"{ISIN}=MBH-HHK", "--state-dir", str(tmp_path / "st"), "--out-dir", str(tmp_path / "out"),
            "--wf-url", wf_url]
    monkeypatch.setattr(schedule, "now_budapest", lambda: bp(2026, 12, 1, 18, 0))
    assert cli.main(args) == 0
    assert FakeWealthfolio.store == {("asset-uuid-1", "2026-11-25"): 10.440001,
                                     ("asset-uuid-1", "2026-11-27"): 10.451,
                                     ("asset-uuid-1", "2026-11-30"): 10.463348}
    state = json.loads((tmp_path / "st" / f"{ISIN}.json").read_text())
    assert state["last_date"] == "2026-11-30"
    assert len(FakeBamosz.posts) == 1

    # same evening again: data expected (Mon) already held -> no request at all
    assert cli.main(args) == 0
    assert len(FakeBamosz.posts) == 1

    # next evening: Tue expected, so it fetches; overlap is reported as already present
    monkeypatch.setattr(schedule, "now_budapest", lambda: bp(2026, 12, 2, 18, 0))
    assert cli.main(args) == 0
    assert len(FakeBamosz.posts) == 2


def test_sync_unknown_symbol_does_not_advance(patch_base, tmp_path, monkeypatch):
    _, wf_url = patch_base
    monkeypatch.setenv("WF_PASSWORD", "secret")
    monkeypatch.setattr(schedule, "now_budapest", lambda: bp(2026, 12, 1, 18, 0))
    assert cli.main(["sync", ISIN, "--state-dir", str(tmp_path / "st"), "--wf-url", wf_url]) == 0
    assert not (tmp_path / "st" / f"{ISIN}.json").exists()


def test_wf_bad_password(patch_base):
    from bamosz.wealthfolio import WealthfolioError
    with pytest.raises(WealthfolioError, match="401"):
        WealthfolioServer(patch_base[1], password="nope").import_quotes([{"symbol": "x", "date": "2026-01-01",
                                                                          "open": 1, "high": 1, "low": 1,
                                                                          "close": 1, "volume": 0,
                                                                          "currency": "HUF"}])


# -- proxy provider ----------------------------------------------------------

@pytest.fixture
def proxy(patch_base, tmp_path, monkeypatch):
    from bamosz.proxy import FundCache, make_server
    clock = {"now": bp(2026, 12, 1, 18, 0)}
    monkeypatch.setattr(schedule, "now_budapest", lambda: clock["now"])
    cache = FundCache(BamoszClient(), tmp_path / "cache", recheck_seconds=3600)
    srv = make_server("127.0.0.1", 0, cache, allowed={ISIN})
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", cache, clock, patch_base
    srv.shutdown()


def get(url):
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(url) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_proxy_history_range_and_cache(proxy):
    url, cache, clock, _ = proxy
    code, body = get(f"{url}/v1/history/{ISIN}?from=2026-11-26&to=2026-12-31")
    assert code == 200 and body["currency"] == "HUF"
    assert body["quotes"] == [
        # volume = units outstanding = nav / close (25 100 000 000 / 10.451)
        {"date": "2026-11-27", "close": 10.451, "volume": 2401684049, "netFlow": 73661401.0,
         "nav": 25100000000.0},
        # netFlow from BAMOSZ's own flow column; volume still nav / close
        {"date": "2026-11-30", "close": 10.463348, "volume": 2410642120, "netFlow": -13113178.0,
         "nav": 25223387400.0},
    ]
    # whole history, still no forward-dated price
    code, body = get(f"{url}/v1/history/{ISIN}?from=2000-01-01&to=2030-01-01")
    assert [q["date"] for q in body["quotes"]] == ["2026-11-25", "2026-11-27", "2026-11-30"]
    code, body = get(f"{url}/v1/latest/{ISIN}")
    assert body == {"isin": ISIN, "name": "SYNTHETIC Hosszú Kötvény Alap", "currency": "HUF",
                    "date": "2026-11-30", "close": 10.463348, "volume": 2410642120, "netFlow": -13113178.0,
                    "nav": 25223387400.0}
    assert len(FakeBamosz.posts) == 1  # three calls, one upstream request


def test_proxy_empty_range_padding(proxy):
    url, *_ = proxy
    _, body = get(f"{url}/v1/history/{ISIN}?from=2026-12-01&to=2026-12-01")
    assert [(q["date"], q["close"]) for q in body["quotes"]] == [("2026-11-30", 10.463348)]


def test_proxy_refresh_schedule(proxy):
    url, cache, clock, _ = proxy
    get(f"{url}/v1/latest/{ISIN}")
    assert len(FakeBamosz.posts) == 1
    # Wed 2 Dec: the fixture already holds a (forward-dated) 2 Dec price -> still current
    clock["now"] = bp(2026, 12, 2, 18, 0)
    get(f"{url}/v1/latest/{ISIN}")
    assert len(FakeBamosz.posts) == 1
    # Fri 4 Dec 18:00: Thu's price is due and missing -> one refresh, then rate-limited for an hour
    clock["now"] = bp(2026, 12, 4, 18, 0)
    get(f"{url}/v1/latest/{ISIN}")
    get(f"{url}/v1/latest/{ISIN}")
    assert len(FakeBamosz.posts) == 2
    # pretend the recheck period passed
    for e in cache._entries.values():
        e.fetched_at -= 3601
    get(f"{url}/v1/latest/{ISIN}")
    assert len(FakeBamosz.posts) == 3


def test_proxy_persists_and_serves_stale(proxy, tmp_path):
    from bamosz.proxy import FundCache
    url, cache, clock, _ = proxy
    get(f"{url}/v1/latest/{ISIN}")
    # a new process reads the cache file and needs no upstream request
    fresh = FundCache(BamoszClient(), tmp_path / "cache")
    assert fresh.history(ISIN).last_date == date(2026, 12, 2)
    assert len(FakeBamosz.posts) == 1
    # upstream broken while data is due: stale data is served, not an error
    clock["now"] = bp(2026, 12, 4, 18, 0)
    FakeBamosz.robots = "User-agent: *\nDisallow: /\n"
    fresh.client._robots = None
    assert fresh.history(ISIN).last_date == date(2026, 12, 2)


def test_proxy_errors(proxy):
    url, *_ = proxy
    assert get(f"{url}/v1/history/HU0000702708")[0] == 400        # bad check digit
    assert get(f"{url}/v1/history/HU0000713821")[0] == 403        # not in allow-list
    assert get(f"{url}/v1/history/{ISIN}?from=yesterday")[0] == 400
    assert get(f"{url}/nope")[0] == 404
    assert get(f"{url}/health")[1]["ok"] is True


def test_register_provider_and_wealthfolio_test(proxy, monkeypatch):
    url, cache, clock, (_, wf_url) = proxy
    monkeypatch.setenv("WF_PASSWORD", "secret")
    args = ["register-provider", "--proxy-url", url, "--wf-url", wf_url, "--test-isin", ISIN]
    assert cli.main(args) == 0
    p = FakeWealthfolio.providers["bamosz"]
    assert p["useAsFallback"] is False
    hist = next(s for s in p["sources"] if s["kind"] == "historical")
    assert hist["url"] == f"{url}/v1/history/{{ISIN}}?from={{FROM}}&to={{TO}}"
    assert (hist["pricePath"], hist["datePath"]) == ("$.quotes[*].close", "$.quotes[*].date")
    # second run updates instead of failing on the duplicate code
    assert cli.main(args) == 0
    assert len(FakeWealthfolio.providers) == 1


def test_register_provider_prints_definition(capsys):
    assert cli.main(["register-provider", "--proxy-url", "http://bamosz-proxy:8080/"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["code"] == "bamosz" and d["sources"][1]["url"] == "http://bamosz-proxy:8080/v1/latest/{ISIN}"


def test_proxy_refreshes_right_after_publication(proxy):
    url, cache, clock, _ = proxy
    clock["now"] = bp(2026, 12, 4, 16, 50)        # Fri before publication: Wed due, 2 Dec held -> current
    get(f"{url}/v1/latest/{ISIN}")
    for e in cache._entries.values():
        e.fetched_at = bp(2026, 12, 4, 16, 50).timestamp()
    clock["now"] = bp(2026, 12, 4, 17, 5)          # Thu's price now due; last fetch predates it
    get(f"{url}/v1/latest/{ISIN}")
    assert len(FakeBamosz.posts) == 2
    assert schedule.publication_time(date(2026, 11, 27)) == bp(2026, 11, 30, 17, 0)


def test_volume_parsing():
    h = parse_history_csv(CSV, ISIN)
    first, nov27, nov30, dec2 = h.prices
    assert first.net_flow is None                                       # nothing to compare with
    assert nov27.net_flow == Decimal("73661401")                        # derived from NAV / price
    assert nov30.net_flow == Decimal("-13113178")                       # BAMOSZ column wins
    # volume: units outstanding = nettó eszközérték / árfolyam, known from the first day
    assert [p.units_outstanding for p in h.prices] == [
        Decimal("2394635786"), Decimal("2401684049"), Decimal("2410642120"), Decimal("2416427889")]
    no_nav = parse_history_csv(CSV.replace('"25 000 000 000"', '""'), ISIN)
    assert no_nav.prices[0].units_outstanding is None
    # the "forgalom vált." (change) column must not be taken for the amount
    h2 = parse_history_csv(CSV.replace('"Napi bef. jegy forgalom"', '"Napi befjegy forgalom vált."'), ISIN)
    assert h2.prices[2].net_flow == Decimal("93731405")  # derived from NAV instead (column ignored)


def test_volume_nulls_keep_alignment():
    from bamosz.proxy import history_payload
    h = parse_history_csv(CSV, ISIN)
    body = history_payload(h, None, None, date(2026, 12, 1))
    # every quote has every key, so "$.quotes[*].volume" lines up with "$.quotes[*].date"
    assert all(set(q) == {"date", "close", "volume", "netFlow", "nav"} for q in body["quotes"])
    assert [q["volume"] for q in body["quotes"]] == [2394635786, 2401684049, 2410642120]
    assert body["quotes"][0]["netFlow"] is None                       # unknown -> null, key kept
    # manual-quote import uses the same volume (0 where BAMOSZ gave no NAV)
    assert [r["volume"] for r in quote_rows(h, h.prices)] == [2394635786, 2401684049, 2410642120, 2416427889]
    no_nav = parse_history_csv(CSV.replace('"25 000 000 000"', '""'), ISIN)
    assert history_payload(no_nav, None, None, date(2026, 12, 1))["quotes"][0]["volume"] is None
    assert quote_rows(no_nav, no_nav.prices[:1])[0]["volume"] == 0


def test_old_cache_files_refetched_once(proxy, tmp_path):
    """Upgrade from a version whose cache had no NAV: the old file must not keep volume null
    until the next publication; it is refetched on first use (and kept as fallback)."""
    from bamosz.proxy import CACHE_FORMAT, FundCache
    url, cache, clock, _ = proxy                      # clock: Tue 1 Dec 18:00, 30 Nov is current
    old = tmp_path / "old"
    old.mkdir()
    (old / f"{ISIN}.json").write_text(json.dumps(       # format-1 file as written by v1.0 (a21a000)
        {"isin": ISIN, "currency": "HUF", "fetched_at": clock["now"].timestamp(),
         "prices": [["2026-11-30", "10.463348"]]}))
    c = FundCache(BamoszClient(), old)
    assert c._entries[ISIN].hist.prices[0].net_flow is None       # still readable
    hist = c.history(ISIN)                                         # but refreshed right away
    assert len(FakeBamosz.posts) == 1 and hist.prices[-2].units_outstanding == Decimal("2410642120")
    saved = json.loads((old / f"{ISIN}.json").read_text())
    assert saved["format"] == CACHE_FORMAT and len(saved["prices"][0]) == 4
    c.history(ISIN)                                                # now current: no new request
    assert len(FakeBamosz.posts) == 1


def test_old_cache_kept_when_bamosz_down(patch_base, tmp_path, monkeypatch):
    from bamosz.proxy import FundCache
    monkeypatch.setattr(schedule, "now_budapest", lambda: bp(2026, 12, 1, 18, 0))
    (tmp_path / f"{ISIN}.json").write_text(json.dumps(
        {"isin": ISIN, "currency": "HUF", "fetched_at": 0, "prices": [["2026-11-30", "10.463348"]]}))
    FakeBamosz.robots = "User-agent: *\nDisallow: /\n"            # every fetch now fails
    c = FundCache(BamoszClient(), tmp_path, recheck_seconds=3600)
    assert c.history(ISIN).prices[0].price == Decimal("10.463348")  # served from cache
    c.history(ISIN)
    assert c.upstream_requests == 1                                # failed retry is throttled


def test_real_export_layout():
    """Export as BAMOSZ served it on 2026-12-02 (more metadata, multi-line quoted field,
    "NEÉ" and "Napi befjegy. forgalom" headers, decimals in the flow)."""
    from bamosz.client import decode
    from bamosz.proxy import history_payload
    raw = (pathlib.Path(__file__).parent / "data" / "HU0000702709_2026-12-02.tsv").read_bytes()
    h = parse_history_csv(decode(raw), ISIN)
    assert (h.name, h.series, h.currency) == ("MBH Hazai Hosszú Kötvény Alap", "A sorozat", "HUF")
    assert [p.date.isoformat() for p in h.prices] == ["2026-11-25", "2026-11-26", "2026-11-27", "2026-11-30"]
    last = h.prices[-1]
    assert (last.price, last.net_asset_value, last.net_flow) == (
        Decimal("10.463348"), Decimal("25223387400"), Decimal("-13113177.56"))
    q = history_payload(h, date(2026, 11, 30), date(2026, 11, 30), date(2026, 12, 2))["quotes"]
    assert q == [{"date": "2026-11-30", "close": 10.463348, "volume": 2410642120,
                  "netFlow": -13113177.56, "nav": 25223387400.0}]
