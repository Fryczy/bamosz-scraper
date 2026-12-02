# bamosz-scraper

Daily prices of Hungarian investment funds from **www.bamosz.hu** for **Wealthfolio**.

Three ways to get the prices in, sharing the same findings:

| | **Proxy provider** (recommended) | Manual quotes: Python `sync` | Manual quotes: add-on |
|---|---|---|---|
| How | `bamosz serve` is registered in Wealthfolio as a *custom market-data provider*; Wealthfolio's own market-data sync asks it | pushes quotes to the Wealthfolio server API, or writes JSON/CSV files | Wealthfolio add-on writes quotes while the app is open |
| Asset setup | normal market-priced asset, preferred provider = BAMOSZ | asset priced manually | asset priced manually |
| Runs | always on (container next to Wealthfolio) | cron or `--loop` container | inside Wealthfolio, at start-up and hourly |

---

## Proxy provider for Wealthfolio

Wealthfolio's custom providers call a URL template per asset (`{ISIN}`, `{FROM}`, `{TO}`) and read prices with
JSONPath; private-network hosts are allowed. Pointing one straight at BAMOSZ works badly (checked in Wealthfolio's
source, main @ 2026-12-01): BAMOSZ only returns the full history, Wealthfolio does not filter rows to the requested
range, rows without a parseable date are stamped "now", and money-market funds' forward-dated prices would be
stored as future quotes. The proxy fixes all of that:

* `GET /v1/history/{ISIN}?from=&to=` → `{"isin","name","currency","quotes":[{"date","close","volume","netFlow","nav"}…]}`
  — only the requested range, never dates after today. An empty range (weekend, holiday, not yet published) returns the
  newest earlier price, which Wealthfolio already has, instead of an error (`--no-pad` turns this off).
* `GET /v1/latest/{ISIN}` (same fields for the newest price), `GET /v1/info/{ISIN}`, `GET /health`.
* **Volume = units outstanding.** Investment funds have no trading volume. The proxy fills Wealthfolio's
  `volume` with the number of fund units in issue that day, `nav / close` (BAMOSZ "Nettó eszközérték" ÷
  "Árfolyam"): e.g. 25 223 387 400 HUF ÷ 10.463348 = 2 410 642 120 units. It shows how the fund's size moves,
  separated from price changes (units rise with net subscriptions, fall with redemptions), and it is always
  positive, so Wealthfolio never rejects the quote for it. `null` on days BAMOSZ gives no net asset value.
  Two extra fields Wealthfolio doesn't map: `nav` (net asset value, fund currency) and `netFlow` (that day's
  net subscriptions minus redemptions in the fund currency; BAMOSZ's "Napi bef. jegy forgalom" or, where the
  export lacks it, derived from the change in units). Every key is always present (null when unknown), because
  Wealthfolio pairs `$.quotes[*].volume` with the dates by position.
* Per-fund cache on disk. BAMOSZ is asked only when a newer price is due (17:00 Budapest on the next business
  day); if the fund reports late, at most once an hour. If BAMOSZ is down, the last good data is served.
  However often Wealthfolio syncs, BAMOSZ sees about one request per fund per day.
* `BAMOSZ_ALLOWED_ISINS` limits which funds it will fetch, so it is not an open relay.

The JSONPath expressions were checked with `jsonpath-rust 0.7.5`, the version Wealthfolio uses.

### Setup

1. Run the proxy next to Wealthfolio (same Docker network):
   ```bash
   docker compose up -d --build                     # service "bamosz-proxy", port 8080 inside the network
   ```
2. Register it in Wealthfolio (creates the provider, or updates it on re-run) and let Wealthfolio test it:
   ```bash
   WF_PASSWORD=... docker compose run --rm bamosz-proxy register-provider \
       --proxy-url http://bamosz-proxy:8080 --wf-url http://wealthfolio:8088 --test-isin HU0000702709
   ```
   `--proxy-url` is the address *Wealthfolio* uses to reach the proxy. Without `--wf-url` the command prints the
   provider JSON, so you can enter it by hand under Settings → Market Data → custom providers.
3. In Wealthfolio, edit each fund asset: fill in **ISIN**, set **Preferred provider** to **BAMOSZ**, keep it
   market-priced (not manual). Then refresh market data.
   The provider is created with *use as fallback* off, so only funds you assign to it use it.

Desktop app instead of a server: run `bamosz serve` (or the container with `ports: 8080:8080`) somewhere the
app can reach and use that URL as `--proxy-url`, e.g. `http://homelab.lan:8080`.

### NixOS

The flake exports the package and a module (`nixosModules.default`, options under `services.bamosz-proxy`):

```nix
# flake.nix
inputs.bamosz-scraper = {
  url = "github:Fryczy/bamosz-scraper";
  inputs.nixpkgs.follows = "nixpkgs";   # the module builds the package with the host's nixpkgs anyway
};

# configuration
imports = [ inputs.bamosz-scraper.nixosModules.default ];
services.bamosz-proxy = {
  enable = true;
  allowedIsins = [ "HU0000702709" ];       # empty = any ISIN
  # Default: hardened systemd service (DynamicUser) on listenAddress:port, 127.0.0.1:8080.
  # When Wealthfolio runs in a container, run the proxy as a Nix-built container on a shared
  # network instead, and use http://bamosz-proxy:8080 in the provider URLs:
  container = {
    enable = true;
    extraOptions = [ "--network=<network Wealthfolio is on>" ];
    # uid / gid (default 65534) own container.dataDir (default /var/lib/bamosz-proxy)
  };
};
```

The module doesn't choose the container runtime (`virtualisation.oci-containers.backend`) and opens no
firewall ports. The package runs the test suite at build time. `nix build` builds the CLI.

---

## How BAMOSZ provides the data

* **Endpoint.** `POST https://www.bamosz.hu/bamosz-public-alapoldal-portlet/kuka.download` with form fields
  `isin=<ISIN>&separator=tab` returns the fund's **entire price history** (the file behind the "Letöltés"
  button on `alapoldal?isin=…`). One request per fund covers any time frame; ranges are cut locally.
  Layout: `"label:","value"` metadata lines (name, series, currency), a `Dátum / Árfolyam / Nettó eszközérték /
  Kifizetett hozam / …` table, newest first, dates `YYYY/MM/DD`, decimal comma, Windows-1250. Days without a
  price have an empty cell and are skipped.
* **Information** (`bamosz info`) comes from the "Főbb információk" table on `alapoldal?isin=…`
  (manager, custodian, category, risk indicator, launch date, …), plus name/series/currency from the export.

### When new data appears (and why the tool only fetches once a day)

Derived from two years of timestamped fetches by two independent public scrapers
(`havasd/pp-data`, `lacisz491/bamosz-proxy`):

* Day **T's price appears on the next Hungarian business day (T+1), in the afternoon** — present at ~16:30
  Budapest time, never present in runs between midnight and 04:30. Friday's price arrives Monday; holidays and
  bridge days (e.g. 23 Oct, Christmas) push it further. So **today's price is never available**.
* Occasionally a fund reports a day later (T+2; the legal deadline is the 2nd business day, 18:00).
* Some **money-market funds publish ahead**: on Friday the site already shows Monday's price. Forward-dated
  prices are dropped by default (`--include-future` keeps them).

Hence: run after **17:00 Budapest time on business days**. Both implementations compute the date that *should*
be available (Hungarian calendar incl. bridge days in Python, statutory holidays in the add-on) and make **no
request at all** for a fund that already has it. Late funds are retried hourly until 23:00 (CLI) / every 2 h
(add-on). The last 7 days are re-sent on every sync so late corrections land.

**robots.txt:** one scraper claims bamosz.hu's robots.txt forbids automated fetching. I could not read it from
my environment, so both implementations download robots.txt first and **refuse to fetch if the endpoint is
disallowed**. Please check https://www.bamosz.hu/robots.txt yourself once.

---

## Manual quotes: Wealthfolio import format (checked against wealthfolio main, 2026-12-01, v3.13)

* **UI import** (Settings → Market Data → Import quotes) takes **CSV only**:
  `symbol,date,open,high,low,close,volume,currency` — `symbol` may be the asset's symbol or id.
* **Server API**: `POST /api/v1/market-data/quotes/import` takes **JSON**
  `{"quotes":[{"symbol","date","open","high","low","close","volume","currency","validationStatus"}],"overwriteExisting":false}`.
  Here `symbol` must be the **asset id**; `push` therefore first calls `/market-data/quotes/check`, which maps
  symbols to asset ids exactly like the UI.
* `volume` in both formats is the same units-outstanding figure as in the proxy (0 when BAMOSZ gave no NAV).
* The asset's quote currency must match the fund currency. Set the fund to **manual pricing** in Wealthfolio
  so the market-data sync doesn't try to price it from Yahoo.

---

## Python CLI

```bash
pip install .                       # Python ≥3.10; only dependency: holidays

bamosz info HU0000702709 --with-history-summary
bamosz history HU0000702709 --all -o all.json                 # every available day (JSON = API body)
bamosz history HU0000702709 --from 2025-01-01 --to 2025-12-31 --format csv -o 2025.csv   # UI-importable
bamosz history HU0000702709 --days 30 --symbol MBH-HHK        # symbol as named in Wealthfolio
bamosz history HU0000702709 --format raw                      # incl. net asset value, dividends
bamosz next-run                                               # expected data date + next publication

bamosz serve --port 8080 --cache-dir ./cache                  # proxy provider (see above)
bamosz register-provider --proxy-url http://host:8080 [--wf-url ... --test-isin ...]

# manual quotes: incremental, schedule-aware; writes files and/or pushes to a Wealthfolio server
bamosz sync HU0000702709=MBH-HHK HU0000713821 --out-dir out --csv
WF_PASSWORD=... bamosz sync HU0000702709=MBH-HHK --wf-url http://wealthfolio:8088
bamosz sync ... --loop        # long-running: sleeps until 17:00 on the next business day
```

`sync` keeps per-fund state in `--state-dir` (`./state`). First run exports all history (or from
`--initial-from`). `WF_TOKEN` env sends a bearer token instead of logging in with a password.

### Docker

Image entrypoint is `bamosz`, default command `serve` (port 8080, cache in `/data`). For manual quotes instead:
`docker run --rm -v bamosz-data:/data -e BAMOSZ_FUNDS=HU0000702709=MYSYMBOL -e WF_URL=... -e WF_PASSWORD=... <image> sync`
from cron at e.g. `15 17 * * 1-5` and `15 21 * * 1-5` (Europe/Budapest), or `sync --loop` as a service.

---

## Wealthfolio add-on

```bash
cd addon && npm install && npm run bundle     # -> dist/bamosz-prices-addon-1.0.0.zip
```
Wealthfolio → Settings → Add-ons → install from file → approve **network access to www.bamosz.hu**, quotes,
accounts and holdings. Then open **BAMOSZ** in the sidebar, link an ISIN to a fund you hold, press *Sync now*.

The add-on deliberately has no `contributes` block, which keeps it *eager*: it starts with Wealthfolio and
checks 15 s after start and hourly. Limitation: nothing runs while Wealthfolio is closed — for unattended
updates on a self-hosted server use the Docker container. First sync writes the whole history one quote at a
time (≈4 000 calls for an old fund, about a minute); use "history from" to limit it.

## Tests
```bash
python -m pytest            # fake BAMOSZ + fake Wealthfolio servers over real HTTP
cd addon && npm test && npm run type-check
```
