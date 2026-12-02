import type { AddonContext, Quote } from "@wealthfolio/addon-sdk";
import {
  DOWNLOAD_PATH, DOWNLOAD_URL, ROBOTS_URL, budapestNow, expectedLatestDate, minusDays, needsFetch,
  parseExport, robotsAllows,
} from "./bamosz";

export interface FundLink {
  isin: string;
  assetId: string;
  label: string; // symbol / name shown in the UI
  currency: string; // asset quote currency
  lastDate?: string | null; // newest price stored in Wealthfolio by this addon
  lastCheckedAt?: string | null;
  lastMessage?: string | null;
  initialFrom?: string | null; // first sync start; empty = whole history
}

const STORAGE_KEY = "fund-links";
const MIN_RECHECK_MS = 2 * 60 * 60 * 1000; // a fund that is late is re-asked at most every 2h
const LOOKBACK_DAYS = 7; // re-send recent days so late corrections land

export async function loadLinks(ctx: AddonContext): Promise<FundLink[]> {
  const raw = await ctx.api.storage.get(STORAGE_KEY);
  return raw ? (JSON.parse(raw) as FundLink[]) : [];
}

export async function saveLinks(ctx: AddonContext, links: FundLink[]): Promise<void> {
  await ctx.api.storage.set(STORAGE_KEY, JSON.stringify(links));
}

let robotsOk: boolean | null = null;

async function checkRobots(ctx: AddonContext): Promise<boolean> {
  if (robotsOk !== null) return robotsOk;
  try {
    const r = await ctx.api.network.request({ url: ROBOTS_URL, method: "GET", timeoutSecs: 20 });
    // 4xx: no robots.txt = allowed; 5xx: be conservative this time, re-check later
    if (r.status >= 500) return false;
    robotsOk = r.status >= 400 ? true : robotsAllows(r.body, DOWNLOAD_PATH);
  } catch {
    return false;
  }
  return robotsOk;
}

function toQuote(assetId: string, date: string, price: number, currency: string): Quote {
  return {
    id: `${assetId}_${date}_MANUAL`,
    createdAt: new Date().toISOString(),
    dataSource: "MANUAL",
    timestamp: `${date}T12:00:00Z`, // Wealthfolio stores manual quotes at noon UTC
    assetId,
    open: price,
    high: price,
    low: price,
    close: price,
    adjclose: price,
    volume: 0,
    currency,
    notes: "BAMOSZ",
  };
}

export interface SyncResult {
  isin: string;
  written: number;
  skipped: boolean;
  message: string;
}

export async function syncFund(
  ctx: AddonContext, link: FundLink, opts: { force?: boolean; now?: Date } = {},
): Promise<SyncResult> {
  const now = opts.now ?? new Date();
  const expected = expectedLatestDate(now);
  if (!opts.force) {
    if (!needsFetch(link.lastDate, now)) {
      return { isin: link.isin, written: 0, skipped: true, message: `up to date (${link.lastDate})` };
    }
    if (link.lastCheckedAt && now.getTime() - Date.parse(link.lastCheckedAt) < MIN_RECHECK_MS) {
      return { isin: link.isin, written: 0, skipped: true, message: `waiting for ${expected}` };
    }
  }
  if (!(await checkRobots(ctx))) {
    throw new Error("bamosz.hu robots.txt does not allow the download endpoint (or it is unreachable)");
  }
  const res = await ctx.api.network.request({
    url: DOWNLOAD_URL,
    method: "POST",
    headers: { "Content-Type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({ isin: link.isin, separator: "tab" }).toString(),
    timeoutSecs: 90,
  });
  if (res.status !== 200) throw new Error(`BAMOSZ answered HTTP ${res.status}`);
  const parsed = parseExport(res.body);
  if (!parsed.prices.length) throw new Error("no prices in BAMOSZ answer (wrong ISIN?)");
  if (parsed.currency && parsed.currency !== link.currency) {
    throw new Error(`fund is quoted in ${parsed.currency}, asset in ${link.currency}`);
  }

  const today = budapestNow(now).day;
  const since = link.lastDate ? minusDays(link.lastDate, LOOKBACK_DAYS) : link.initialFrom || "";
  // money-market funds publish forward-dated prices; never store future quotes
  const points = parsed.prices.filter((p) => p.date > since && p.date <= today);
  for (const p of points) {
    await ctx.api.quotes.update(link.assetId, toQuote(link.assetId, p.date, p.price, link.currency));
  }
  const newest = points.length ? points[points.length - 1].date : link.lastDate ?? null;
  link.lastDate = newest && (!link.lastDate || newest > link.lastDate) ? newest : link.lastDate;
  link.lastCheckedAt = now.toISOString();
  link.lastMessage =
    `${points.length} price(s) written, newest ${newest ?? "-"}` +
    (newest && newest < expected ? ` (fund has not reported ${expected} yet)` : "");
  return { isin: link.isin, written: points.length, skipped: false, message: link.lastMessage };
}

let running = false;

export async function syncAll(ctx: AddonContext, force = false): Promise<SyncResult[]> {
  if (running) return [];
  running = true;
  try {
    const links = await loadLinks(ctx);
    const results: SyncResult[] = [];
    let written = 0;
    for (const link of links) {
      try {
        const r = await syncFund(ctx, link, { force });
        results.push(r);
        written += r.written;
      } catch (e) {
        link.lastCheckedAt = new Date().toISOString();
        link.lastMessage = `error: ${(e as Error).message}`;
        results.push({ isin: link.isin, written: 0, skipped: false, message: link.lastMessage });
        ctx.api.logger.error(`BAMOSZ ${link.isin}: ${(e as Error).message}`);
      }
      await saveLinks(ctx, links);
    }
    if (written) {
      ctx.api.query.invalidateQueries(["quotes"]);
      ctx.api.query.invalidateQueries(["holdings"]);
      ctx.api.logger.info(`BAMOSZ: ${written} price(s) imported`);
    }
    return results;
  } finally {
    running = false;
  }
}
