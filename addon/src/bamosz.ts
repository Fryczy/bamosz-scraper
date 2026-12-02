// Pure logic: BAMOSZ export parsing + publication schedule. No host APIs here,
// so it can be unit-tested with plain Node.

export const BAMOSZ_HOST = "www.bamosz.hu";
export const DOWNLOAD_URL = `https://${BAMOSZ_HOST}/bamosz-public-alapoldal-portlet/kuka.download`;
export const ROBOTS_URL = `https://${BAMOSZ_HOST}/robots.txt`;
export const DOWNLOAD_PATH = "/bamosz-public-alapoldal-portlet/kuka.download";

/** Prices for business day T appear on BAMOSZ on T+1 (Hungarian business day), ~16:30 Budapest. */
export const PUBLISH_HOUR = 17;

export interface PricePoint {
  date: string; // YYYY-MM-DD
  price: number;
}

export interface ParsedHistory {
  currency: string | null;
  prices: PricePoint[]; // oldest first
}

const ISIN_RE = /^[A-Z]{2}[A-Z0-9]{9}[0-9]$/;

export function isValidIsin(isin: string): boolean {
  if (!ISIN_RE.test(isin)) return false;
  const digits = isin
    .split("")
    .map((c) => parseInt(c, 36).toString())
    .join("");
  let sum = 0;
  for (let i = 0; i < digits.length; i++) {
    let n = Number(digits[digits.length - 1 - i]);
    if (i % 2 === 1) {
      n *= 2;
      if (n > 9) n -= 9;
    }
    sum += n;
  }
  return sum % 10 === 0;
}

/**
 * Parse the kuka.download export. The host network broker decodes bodies as
 * UTF-8 (lossy) while the file is Windows-1250, so accented header text is
 * unreliable: rows are recognised by their date cell instead.
 */
export function parseExport(text: string): ParsedHistory {
  const byDate = new Map<string, number>();
  let currency: string | null = null;
  for (const line of text.split(/\r?\n/)) {
    const cells = line.split(/\t|;|,(?=")/).map((c) => c.trim().replace(/^"|"$/g, "").trim());
    if (cells.length < 2) continue;
    if (/devizaneme/i.test(cells[0]) && /^[A-Z]{3}$/.test(cells[1])) currency = cells[1];
    const m = /^(\d{4})[/.-](\d{2})[/.-](\d{2})\.?$/.exec(cells[0]);
    if (!m) continue;
    const raw = cells[1].replace(/[\s ]/g, "").replace(",", ".");
    if (!raw) continue; // no price published that day
    const price = Number(raw);
    if (!Number.isFinite(price) || price <= 0) continue;
    byDate.set(`${m[1]}-${m[2]}-${m[3]}`, price);
  }
  const prices = [...byDate.entries()]
    .sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))
    .map(([date, price]) => ({ date, price }));
  return { currency, prices };
}

/** Minimal robots.txt check for `User-agent: *` (longest-match Allow/Disallow). */
export function robotsAllows(robots: string, path: string): boolean {
  let applies = false;
  let best: { len: number; allow: boolean } = { len: -1, allow: true };
  for (const rawLine of robots.split(/\r?\n/)) {
    const line = rawLine.replace(/#.*/, "").trim();
    const [k, ...rest] = line.split(":");
    const key = k?.trim().toLowerCase();
    const value = rest.join(":").trim();
    if (key === "user-agent") applies = value === "*";
    else if (applies && (key === "allow" || key === "disallow") && value && path.startsWith(value)) {
      if (value.length > best.len) best = { len: value.length, allow: key === "allow" };
    }
  }
  return best.allow;
}

// ---- Hungarian business-day calendar --------------------------------------
// Statutory holidays incl. Easter-based ones. Government "bridge days"
// (pihenőnap) change yearly and are not modelled: on such a day the addon
// just makes one extra request.

function easterSunday(y: number): Date {
  const a = y % 19, b = Math.floor(y / 100), c = y % 100, d = Math.floor(b / 4), e = b % 4;
  const f = Math.floor((b + 8) / 25), g = Math.floor((b - f + 1) / 3);
  const h = (19 * a + b - d - g + 15) % 30, i = Math.floor(c / 4), k = c % 4;
  const l = (32 + 2 * e + 2 * i - h - k) % 7, m = Math.floor((a + 11 * h + 22 * l) / 451);
  const month = Math.floor((h + l - 7 * m + 114) / 31), day = ((h + l - 7 * m + 114) % 31) + 1;
  return new Date(Date.UTC(y, month - 1, day));
}

const iso = (d: Date) => d.toISOString().slice(0, 10);
const addDays = (d: Date, n: number) => new Date(d.getTime() + n * 86400000);

const holidayCache = new Map<number, Set<string>>();
function holidays(y: number): Set<string> {
  let s = holidayCache.get(y);
  if (!s) {
    const e = easterSunday(y);
    s = new Set([
      ...["01-01", "03-15", "05-01", "08-20", "10-23", "11-01", "12-24", "12-25", "12-26"].map((md) => `${y}-${md}`),
      iso(addDays(e, -2)), iso(addDays(e, 1)), iso(addDays(e, 50)),
    ]);
    holidayCache.set(y, s);
  }
  return s;
}

export function isBusinessDay(day: string): boolean {
  const d = new Date(`${day}T00:00:00Z`);
  const wd = d.getUTCDay();
  return wd !== 0 && wd !== 6 && !holidays(d.getUTCFullYear()).has(day);
}

export function previousBusinessDay(day: string): string {
  let d = addDays(new Date(`${day}T00:00:00Z`), -1);
  while (!isBusinessDay(iso(d))) d = addDays(d, -1);
  return iso(d);
}

/** Current date and hour in Europe/Budapest. */
export function budapestNow(now: Date = new Date()): { day: string; hour: number } {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "Europe/Budapest", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", hourCycle: "h23",
  }).formatToParts(now);
  const get = (t: string) => parts.find((p) => p.type === t)!.value;
  return { day: `${get("year")}-${get("month")}-${get("day")}`, hour: Number(get("hour")) };
}

/** Newest price date BAMOSZ should normally show right now. */
export function expectedLatestDate(now: Date = new Date()): string {
  const { day, hour } = budapestNow(now);
  if (isBusinessDay(day) && hour >= PUBLISH_HOUR) return previousBusinessDay(day);
  const lastPublication = isBusinessDay(day) ? previousBusinessDay(day) : previousBusinessDay(addIsoDays(day, 1));
  return previousBusinessDay(lastPublication);
}

function addIsoDays(day: string, n: number): string {
  return iso(addDays(new Date(`${day}T00:00:00Z`), n));
}

export function needsFetch(lastDate: string | null | undefined, now: Date = new Date()): boolean {
  return !lastDate || lastDate < expectedLatestDate(now);
}

export function minusDays(day: string, n: number): string {
  return addIsoDays(day, -n);
}
