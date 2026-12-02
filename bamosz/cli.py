"""Command line: bamosz info | history | sync | next-run"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

from . import schedule
from .client import BamoszClient, BamoszError, history_to_dict, validate_isin
from .wealthfolio import WealthfolioServer, quote_rows, to_csv, to_import_json

log = logging.getLogger("bamosz")


def _date(s: str) -> date:
    return date.fromisoformat(s.replace("/", "-").replace(".", "-").rstrip("-"))


def _fund_specs(values: list[str]) -> list[tuple[str, str | None]]:
    """ISIN or ISIN=WEALTHFOLIO_SYMBOL; also read BAMOSZ_FUNDS env (comma/space separated)."""
    items = list(values) + os.environ.get("BAMOSZ_FUNDS", "").replace(",", " ").split()
    out, seen = [], set()
    for item in items:
        isin, _, sym = item.partition("=")
        isin = validate_isin(isin)
        if isin not in seen:
            seen.add(isin)
            out.append((isin, sym or None))
    if not out:
        raise SystemExit("no funds given (arguments or BAMOSZ_FUNDS)")
    return out


def _emit(obj, out: str | None) -> None:
    text = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=2)
    if out and out != "-":
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
        log.info("wrote %s", out)
    else:
        sys.stdout.write(text if text.endswith("\n") else text + "\n")


def _render(hist, points, fmt: str, symbol: str | None, overwrite: bool):
    if fmt == "raw":
        d = history_to_dict(hist)
        d["prices"] = [p for p in d["prices"] if p["date"] in {x.date.isoformat() for x in points}]
        return d
    rows = quote_rows(hist, points, symbol)
    return to_csv(rows) if fmt == "csv" else to_import_json(rows, overwrite)


def _client(args) -> BamoszClient:
    return BamoszClient(respect_robots=not args.ignore_robots)


# -- commands --------------------------------------------------------------

def cmd_info(args) -> int:
    c = _client(args)
    result = []
    for isin, _ in _fund_specs(args.funds):
        info = c.fetch_info(isin)
        if args.with_history_summary or len(info) <= 2:
            # the CSV header also carries name/series/currency, and gives the data range
            h = c.fetch_history(isin)
            info.setdefault("name", h.name)
            info.setdefault("series", h.series)
            info.setdefault("currency", h.currency)
            info["history_first_date"] = h.first_date.isoformat() if h.first_date else None
            info["history_last_date"] = h.last_date.isoformat() if h.last_date else None
            info["history_points"] = len(h.prices)
        result.append(info)
    _emit(result if len(result) > 1 else result[0], args.output)
    return 0


def cmd_history(args) -> int:
    (isin, sym), = _fund_specs([args.isin])
    sym = args.symbol or sym
    start, end = args.date_from, args.date_to
    if args.days:
        start = date.today() - timedelta(days=args.days)
    if args.all:
        start = end = None
    hist = _client(args).fetch_history(isin)
    today = schedule.now_budapest().date()
    points = hist.between(start, end)
    if not args.include_future:
        dropped = [p for p in points if p.date > today]
        if dropped:
            log.info("%s: dropped %d forward-dated price(s) (%s..)", isin, len(dropped), dropped[0].date)
        points = [p for p in points if p.date <= today]
    exp = schedule.expected_latest_date()
    if end is None or end >= exp:
        if hist.last_date and hist.last_date < exp:
            log.warning("%s: newest price is %s, %s was expected by now - fund reports late or "
                        "the site has not updated yet", isin, hist.last_date, exp)
        if end is not None and end > exp:
            log.info("prices after %s are not published yet (BAMOSZ shows day T on T+1 after ~%s)",
                     exp, schedule.PUBLISH_TIME.strftime("%H:%M"))
    log.info("%s %s: %d price(s) %s..%s", isin, hist.name, len(points),
             points[0].date if points else "-", points[-1].date if points else "-")
    _emit(_render(hist, points, args.format, sym, args.overwrite), args.output)
    return 0


def _state_path(state_dir: Path, isin: str) -> Path:
    return state_dir / f"{isin}.json"


def _load_state(state_dir: Path, isin: str) -> dict:
    p = _state_path(state_dir, isin)
    return json.loads(p.read_text()) if p.exists() else {}


def _save_state(state_dir: Path, isin: str, state: dict) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    tmp = _state_path(state_dir, isin).with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(_state_path(state_dir, isin))


def sync_once(args, now: datetime | None = None) -> list[str]:
    """One incremental pass. Returns ISINs still missing the expected date."""
    client = _client(args)
    state_dir, out_dir = Path(args.state_dir), Path(args.out_dir) if args.out_dir else None
    server = (WealthfolioServer(args.wf_url, password=args.wf_password or os.environ.get("WF_PASSWORD"),
                                token=os.environ.get("WF_TOKEN")) if args.wf_url else None)
    now = now or schedule.now_budapest()
    expected = schedule.expected_latest_date(now)
    lagging = []
    for isin, sym in _fund_specs(args.funds):
        st = _load_state(state_dir, isin)
        last = date.fromisoformat(st["last_date"]) if st.get("last_date") else None
        if not args.force and not schedule.needs_fetch(last, now):
            log.info("%s: up to date (have %s, expected %s) - no request", isin, last, expected)
            continue
        try:
            hist = client.fetch_history(isin)
        except BamoszError as e:
            log.error("%s: %s", isin, e)
            lagging.append(isin)
            continue
        today = now.date()
        # re-send a few days back so late corrections/T+2 reports are picked up
        since = (last - timedelta(days=args.lookback_days)) if last else args.initial_from
        points = [p for p in hist.between(since, None) if p.date <= today]
        newest = points[-1].date if points else last
        log.info("%s %s: %d price(s) to export, newest %s (expected %s)",
                 isin, hist.name, len(points), newest, expected)
        rows = quote_rows(hist, points, sym)
        if out_dir and rows:
            stamp = now.strftime("%Y%m%d")
            _emit(to_import_json(rows, args.overwrite), str(out_dir / f"{isin}_{stamp}.json"))
            if args.csv:
                _emit(to_csv(rows), str(out_dir / f"{isin}_{stamp}.csv"))
        if server and rows:
            res = server.import_quotes(rows, overwrite=args.overwrite)
            log.info("%s: Wealthfolio imported %d, already present %d", isin, res["imported"],
                     res["already_present"])
            for e in res["errors"][:5]:
                log.error("%s: %s", isin, e)
            if res["errors"] and not res["imported"]:
                lagging.append(isin)
                continue  # don't advance state when nothing could be stored
        st.update(isin=isin, name=hist.name, currency=hist.currency,
                  last_date=newest.isoformat() if newest else None, checked_at=now.isoformat())
        _save_state(state_dir, isin, st)
        if newest is None or newest < expected:
            lagging.append(isin)
    return lagging


def cmd_sync(args) -> int:
    if not args.loop:
        return 1 if sync_once(args) and args.strict else 0
    log.info("loop mode: runs after %s Budapest time on Hungarian business days",
             schedule.PUBLISH_TIME.strftime("%H:%M"))
    while True:
        lagging = sync_once(args)
        now = schedule.now_budapest()
        if lagging and now.hour < args.retry_until_hour:
            wake = now + timedelta(minutes=args.retry_minutes)
            log.info("still waiting for %s; retry at %s", ", ".join(lagging), wake.strftime("%H:%M"))
        else:
            wake = schedule.next_publication(now)
            log.info("next run %s", wake.isoformat(timespec="minutes"))
        time.sleep(max(60, (wake - schedule.now_budapest()).total_seconds()))


def cmd_serve(args) -> int:
    from .proxy import FundCache, make_server

    allowed = os.environ.get("BAMOSZ_ALLOWED_ISINS", "").replace(",", " ").split()
    allowed_set = {validate_isin(i) for i in allowed} or None
    cache = FundCache(_client(args), Path(args.cache_dir) if args.cache_dir else None,
                      recheck_seconds=args.recheck_minutes * 60)
    srv = make_server(args.host, args.port, cache, allowed_set, pad_empty=not args.no_pad)
    log.info("BAMOSZ proxy on http://%s:%d (cache %s, %s)", args.host, args.port, args.cache_dir or "memory",
             f"{len(allowed_set)} allowed ISINs" if allowed_set else "any ISIN")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def cmd_register_provider(args) -> int:
    from .proxy import provider_definition

    definition = provider_definition(args.proxy_url, args.code)
    if not args.wf_url:
        _emit(definition, args.output)  # print it for manual entry / inspection
        return 0
    server = WealthfolioServer(args.wf_url, password=args.wf_password or os.environ.get("WF_PASSWORD"),
                               token=os.environ.get("WF_TOKEN"))
    log.info("custom provider '%s' %s in Wealthfolio", args.code, server.register_provider(definition))
    if args.test_isin:
        for src in definition["sources"]:
            r = server.test_source(src, validate_isin(args.test_isin))
            status = "OK" if r.get("success") else "FAILED"
            log.info("test %s source: %s price=%s date=%s %s", src["kind"], status, r.get("price"), r.get("date"),
                     r.get("error") or "")
            if not r.get("success"):
                return 1
    return 0


def cmd_next_run(args) -> int:
    now = schedule.now_budapest()
    _emit({"now": now.isoformat(timespec="minutes"),
           "expected_latest_price_date": schedule.expected_latest_date(now).isoformat(),
           "next_publication": schedule.next_publication(now).isoformat(timespec="minutes")}, None)
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="bamosz", description="BAMOSZ fund prices -> Wealthfolio")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--ignore-robots", action="store_true", help=argparse.SUPPRESS)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("info", help="fund information (Főbb információk)")
    s.add_argument("funds", nargs="*", metavar="ISIN")
    s.add_argument("--with-history-summary", action="store_true", help="also download history for date range")
    s.add_argument("-o", "--output")
    s.set_defaults(func=cmd_info)

    s = sub.add_parser("history", help="price history for one fund")
    s.add_argument("isin")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--all", action="store_true", help="every available day (default if no range)")
    g.add_argument("--days", type=int, help="last N calendar days")
    s.add_argument("--from", dest="date_from", type=_date)
    s.add_argument("--to", dest="date_to", type=_date)
    s.add_argument("--format", choices=["json", "csv", "raw"], default="json",
                   help="json: Wealthfolio import API body; csv: Wealthfolio UI quote import; raw: all fields")
    s.add_argument("--symbol", help="Wealthfolio symbol / asset id to write (default: ISIN)")
    s.add_argument("--overwrite", action="store_true", help="set overwriteExisting in JSON")
    s.add_argument("--include-future", action="store_true", help="keep forward-dated (money-market) prices")
    s.add_argument("-o", "--output")
    s.set_defaults(func=cmd_history)

    s = sub.add_parser("sync", help="incremental, publication-aware export / push")
    s.add_argument("funds", nargs="*", metavar="ISIN[=SYMBOL]")
    s.add_argument("--state-dir", default=os.environ.get("BAMOSZ_STATE_DIR", "./state"))
    s.add_argument("--out-dir", default=os.environ.get("BAMOSZ_OUT_DIR"))
    s.add_argument("--csv", action="store_true", help="also write the UI-importable CSV")
    s.add_argument("--wf-url", default=os.environ.get("WF_URL"), help="push to Wealthfolio server")
    s.add_argument("--wf-password", default=None, help="or WF_PASSWORD env; WF_TOKEN env for bearer")
    s.add_argument("--initial-from", type=_date, default=None, help="first sync start (default: all history)")
    s.add_argument("--lookback-days", type=int, default=7)
    s.add_argument("--overwrite", action="store_true")
    s.add_argument("--force", action="store_true", help="fetch even if no new data is expected")
    s.add_argument("--strict", action="store_true", help="exit 1 if a fund lacks the expected date")
    s.add_argument("--loop", action="store_true", help="run forever on the publication schedule")
    s.add_argument("--retry-minutes", type=int, default=60)
    s.add_argument("--retry-until-hour", type=int, default=23)
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("serve", help="run the HTTP proxy that Wealthfolio uses as a custom market-data provider")
    s.add_argument("--host", default=os.environ.get("BAMOSZ_HOST", "0.0.0.0"))
    s.add_argument("--port", type=int, default=int(os.environ.get("BAMOSZ_PORT", "8080")))
    s.add_argument("--cache-dir", default=os.environ.get("BAMOSZ_CACHE_DIR", "./cache"))
    s.add_argument("--recheck-minutes", type=int, default=60,
                   help="when a fund's price is due but missing, ask BAMOSZ at most this often")
    s.add_argument("--no-pad", action="store_true",
                   help="return an empty list for ranges without prices instead of the newest earlier price")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("register-provider", help="create/update the BAMOSZ custom provider in Wealthfolio")
    s.add_argument("--proxy-url", required=True,
                   help="URL at which the Wealthfolio server/app reaches the proxy, e.g. http://bamosz-proxy:8080")
    s.add_argument("--wf-url", default=os.environ.get("WF_URL"), help="omit to just print the definition")
    s.add_argument("--wf-password", default=None)
    s.add_argument("--code", default="bamosz")
    s.add_argument("--test-isin", help="afterwards let Wealthfolio test both sources with this ISIN")
    s.add_argument("-o", "--output")
    s.set_defaults(func=cmd_register_provider)

    s = sub.add_parser("next-run", help="show expected data date and next publication time")
    s.set_defaults(func=cmd_next_run)

    args = p.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    try:
        return args.func(args)
    except (BamoszError, ValueError) as e:
        log.error("%s", e)
        return 2


if __name__ == "__main__":
    sys.exit(main())
