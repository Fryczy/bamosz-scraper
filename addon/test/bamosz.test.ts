import { test } from "node:test";
import assert from "node:assert/strict";
import { expectedLatestDate, isValidIsin, needsFetch, parseExport, robotsAllows } from "../src/bamosz.ts";

// Broker decodes cp1250 as lossy UTF-8: accented header letters become U+FFFD.
const EXPORT = [
  '"Alap neve:"\t"SYNTHETIC Hossz� K�tv�ny Alap"',
  '"Befektet�si jegy devizaneme:"\t"HUF"',
  '"D�tum"\t"�rfolyam"\t"Nett� eszk�z�rt�k"',
  '"2026/12/02"\t"10,470000"\t"1"',
  '"2026/11/30"\t"10,463348"\t"25 223 387 400"',
  '"2026/11/26"\t""\t""',
  '"2026/11/25"\t"10,440001"\t"1"',
].join("\r\n");

test("parse export", () => {
  const p = parseExport(EXPORT);
  assert.equal(p.currency, "HUF");
  assert.deepEqual(p.prices, [
    { date: "2026-11-25", price: 10.440001 },
    { date: "2026-11-30", price: 10.463348 },
    { date: "2026-12-02", price: 10.47 },
  ]);
});

test("isin", () => {
  assert.ok(isValidIsin("HU0000702709"));
  assert.ok(!isValidIsin("HU0000702708"));
});

test("robots", () => {
  const path = "/bamosz-public-alapoldal-portlet/kuka.download";
  assert.ok(robotsAllows("User-agent: *\nDisallow: /web/guest/", path));
  assert.ok(!robotsAllows("User-agent: *\nDisallow: /", path));
  assert.ok(robotsAllows("User-agent: *\nDisallow: /\nAllow: /bamosz-public", path));
  assert.ok(robotsAllows("User-agent: badbot\nDisallow: /", path));
});

const at = (s: string) => new Date(s); // UTC instants; Budapest is UTC+1 in winter
test("schedule", () => {
  assert.equal(expectedLatestDate(at("2026-12-01T17:00:00Z")), "2026-11-30"); // Tue 18:00
  assert.equal(expectedLatestDate(at("2026-12-01T08:00:00Z")), "2026-11-27"); // Tue 09:00
  assert.equal(expectedLatestDate(at("2026-11-28T11:00:00Z")), "2026-11-26"); // Sat
  assert.equal(expectedLatestDate(at("2026-10-26T17:00:00Z")), "2026-10-22"); // after 23 Oct
  assert.equal(expectedLatestDate(at("2026-12-28T17:00:00Z")), "2026-12-23"); // after Christmas
  assert.ok(!needsFetch("2026-11-30", at("2026-12-01T17:00:00Z")));
  assert.ok(needsFetch("2026-11-27", at("2026-12-01T17:00:00Z")));
});
