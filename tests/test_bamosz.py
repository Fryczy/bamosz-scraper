"""Offline tests: fake BAMOSZ + fake Wealthfolio over real HTTP. Fixture data is synthetic."""

import json
import threading
from datetime import date, datetime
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

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/v1/auth/login":
            if payload["password"] != "secret":
                return self._json(401, {"error": "bad"})
            return self._json(200, {"authenticated": True}, {"Set-Cookie": "wf_session=abc; Path=/"})
        if "wf_session=abc" not in (self.headers.get("Cookie") or ""):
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
        "close": 10.440001, "volume": 0, "currency": "HUF", "validationStatus": "valid"}]}
    assert to_csv(rows) == ("symbol,date,open,high,low,close,volume,currency\n"
                            "MBH-HHK,2026-11-25,10.440001,10.440001,10.440001,10.440001,0,HUF\n")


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
