# bamosz-wealthfolio

Daily prices of Hungarian investment funds from **www.bamosz.hu**, imported into **Wealthfolio**.

Two ways to run it, sharing the same findings:

| | `addon/` – Wealthfolio add-on | `bamosz/` – Python CLI / Docker |
|---|---|---|
| Runs | inside Wealthfolio (desktop or self-hosted web UI), at start-up and hourly **while the app is open** | unattended, on a server (cron or `--loop` container) |
| Writes | manual quotes via the add-on API | JSON / CSV files, and/or pushes to the Wealthfolio server API |
| Use when | you use the desktop app, or don't mind a sync when you open it | you self-host Wealthfolio and want prices even when nobody opens it |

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

## Wealthfolio import format (checked against wealthfolio main, 2026-12-01, v3.13)

* **UI import** (Settings → Market Data → Import quotes) takes **CSV only**:
  `symbol,date,open,high,low,close,volume,currency` — `symbol` may be the asset's symbol or id.
* **Server API**: `POST /api/v1/market-data/quotes/import` takes **JSON**
  `{"quotes":[{"symbol","date","open","high","low","close","volume","currency","validationStatus"}],"overwriteExisting":false}`.
  Here `symbol` must be the **asset id**; `push` therefore first calls `/market-data/quotes/check`, which maps
  symbols to asset ids exactly like the UI.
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

# incremental, schedule-aware; writes files and/or pushes to a Wealthfolio server
bamosz sync HU0000702709=MBH-HHK HU0000713821 --out-dir out --csv
WF_PASSWORD=... bamosz sync HU0000702709=MBH-HHK --wf-url http://wealthfolio:8088
bamosz sync ... --loop        # long-running: sleeps until 17:00 on the next business day
```

`sync` keeps per-fund state in `--state-dir` (`./state`). First run exports all history (or from
`--initial-from`). `WF_TOKEN` env sends a bearer token instead of logging in with a password.

### Docker

```bash
docker compose up -d --build      # see compose.yml: BAMOSZ_FUNDS, WF_URL, WF_PASSWORD
```
Image entrypoint is `bamosz`; default command `sync --loop --csv`; state and files in `/data`.
For cron instead of the loop: `docker run --rm -v ./data:/data -e BAMOSZ_FUNDS=... bamosz-wealthfolio sync`
at e.g. `15 17 * * 1-5` and `15 21 * * 1-5` (Europe/Budapest).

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
