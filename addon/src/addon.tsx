import type { AddonContext, AddonEnableFunction, AddonRouteRenderContext } from "@wealthfolio/addon-sdk";
import { useEffect, useState } from "react";
import { createRoot, type Root } from "react-dom/client";
import { expectedLatestDate, isValidIsin } from "./bamosz";
import { type FundLink, loadLinks, saveLinks, syncAll } from "./sync";

const ROUTE_ID = "bamosz-prices";
const ROUTE_PATH = "/addons/bamosz-prices-addon";
const AUTO_CHECK_MS = 60 * 60 * 1000; // cheap: no request unless new data is due

interface AssetOption {
  id: string;
  label: string;
  currency: string;
}

async function loadAssets(ctx: AddonContext): Promise<AssetOption[]> {
  const seen = new Map<string, AssetOption>();
  for (const account of await ctx.api.accounts.getAll()) {
    for (const h of await ctx.api.portfolio.getHoldings(account.id)) {
      const i = h.instrument;
      if (i && !seen.has(i.id)) {
        seen.set(i.id, { id: i.id, label: `${i.symbol}${i.name ? ` – ${i.name}` : ""}`, currency: i.currency });
      }
    }
  }
  return [...seen.values()].sort((a, b) => a.label.localeCompare(b.label));
}

const box: React.CSSProperties = { border: "1px solid var(--border, #ddd)", borderRadius: 8, padding: 16, marginBottom: 16 };
const input: React.CSSProperties = { padding: "6px 8px", border: "1px solid var(--border, #ccc)", borderRadius: 6, background: "transparent", color: "inherit" };
const btn: React.CSSProperties = { ...input, cursor: "pointer", fontWeight: 600 };
const cell: React.CSSProperties = { padding: "6px 8px", borderBottom: "1px solid var(--border, #eee)", textAlign: "left", verticalAlign: "top" };

function BamoszPage({ ctx }: { ctx: AddonContext }) {
  const [links, setLinks] = useState<FundLink[]>([]);
  const [assets, setAssets] = useState<AssetOption[]>([]);
  const [isin, setIsin] = useState("");
  const [assetId, setAssetId] = useState("");
  const [from, setFrom] = useState("");
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");

  const refresh = async () => setLinks(await loadLinks(ctx));
  useEffect(() => {
    refresh();
    loadAssets(ctx).then(setAssets).catch((e) => setMsg(`Could not list holdings: ${e.message}`));
  }, []);

  const add = async () => {
    const code = isin.trim().toUpperCase();
    const asset = assets.find((a) => a.id === assetId);
    if (!isValidIsin(code)) return setMsg("That is not a valid ISIN.");
    if (!asset) return setMsg("Pick the Wealthfolio asset to price.");
    const next = [...links.filter((l) => l.isin !== code),
      { isin: code, assetId: asset.id, label: asset.label, currency: asset.currency, initialFrom: from || null }];
    await saveLinks(ctx, next);
    setLinks(next);
    setIsin("");
    setMsg(`Linked ${code} → ${asset.label}. Run a sync to load its history.`);
  };

  const remove = async (code: string) => {
    const next = links.filter((l) => l.isin !== code);
    await saveLinks(ctx, next);
    setLinks(next);
  };

  const sync = async (force: boolean) => {
    setBusy(true);
    setMsg("Syncing… the first sync of a fund writes its whole history and can take a minute.");
    try {
      const res = await syncAll(ctx, force);
      setMsg(res.map((r) => `${r.isin}: ${r.message}`).join(" · ") || "Nothing to do.");
    } catch (e) {
      setMsg(`Sync failed: ${(e as Error).message}`);
    } finally {
      setBusy(false);
      refresh();
    }
  };

  return (
    <div style={{ padding: 24, maxWidth: 1000, margin: "0 auto" }}>
      <h1 style={{ fontSize: 24, fontWeight: 700, marginBottom: 4 }}>BAMOSZ fund prices</h1>
      <p style={{ opacity: 0.75, marginBottom: 16 }}>
        Daily prices of Hungarian investment funds from bamosz.hu. A fund's price for a day is published on the next
        business day after ~16:30 Budapest time, so today's price is never available. Newest price expected now:{" "}
        <b>{expectedLatestDate()}</b>. Checks run when Wealthfolio starts and hourly while it is open; BAMOSZ is only
        asked when new data is due.
      </p>

      <div style={box}>
        <h2 style={{ fontWeight: 600, marginBottom: 8 }}>Link a fund</h2>
        <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
          <input style={input} placeholder="ISIN, e.g. HU0000702709" value={isin} onChange={(e) => setIsin(e.target.value)} />
          <select style={input} value={assetId} onChange={(e) => setAssetId(e.target.value)}>
            <option value="">Wealthfolio asset…</option>
            {assets.map((a) => (
              <option key={a.id} value={a.id}>{a.label} ({a.currency})</option>
            ))}
          </select>
          <label style={{ display: "flex", alignItems: "center", gap: 4 }}>
            history from
            <input style={input} type="date" value={from} onChange={(e) => setFrom(e.target.value)} title="empty = all available" />
          </label>
          <button style={btn} onClick={add}>Add</button>
        </div>
      </div>

      <div style={box}>
        <div style={{ display: "flex", gap: 8, marginBottom: 8 }}>
          <button style={btn} disabled={busy} onClick={() => sync(false)}>Sync now</button>
          <button style={btn} disabled={busy} onClick={() => sync(true)} title="ask BAMOSZ even if no new data is due">Force sync</button>
        </div>
        {msg && <p style={{ marginBottom: 8 }}>{msg}</p>}
        <table style={{ width: "100%", borderCollapse: "collapse" }}>
          <thead>
            <tr>{["ISIN", "Asset", "Newest price", "Last check", "Status", ""].map((h) => <th key={h} style={cell}>{h}</th>)}</tr>
          </thead>
          <tbody>
            {links.map((l) => (
              <tr key={l.isin}>
                <td style={cell}><a href={`https://www.bamosz.hu/alapoldal?isin=${l.isin}`} target="_blank" rel="noreferrer">{l.isin}</a></td>
                <td style={cell}>{l.label}</td>
                <td style={cell}>{l.lastDate ?? "–"}</td>
                <td style={cell}>{l.lastCheckedAt ? new Date(l.lastCheckedAt).toLocaleString() : "–"}</td>
                <td style={cell}>{l.lastMessage ?? ""}</td>
                <td style={cell}><button style={btn} onClick={() => remove(l.isin)}>Remove</button></td>
              </tr>
            ))}
            {!links.length && <tr><td style={cell} colSpan={6}>No funds linked yet.</td></tr>}
          </tbody>
        </table>
      </div>
    </div>
  );
}

let addonCtx: AddonContext | undefined;
let reactRoot: Root | undefined;
let rootElement: HTMLElement | undefined;

function renderPage({ root }: AddonRouteRenderContext) {
  if (!reactRoot || rootElement !== root) {
    reactRoot?.unmount();
    reactRoot = createRoot(root);
    rootElement = root;
  }
  reactRoot.render(<BamoszPage ctx={addonCtx!} />);
}

// No `contributes` in manifest.json on purpose: that keeps the addon *eager*,
// so enable() runs at app start and the automatic sync works without opening the page.
const enable: AddonEnableFunction = (ctx) => {
  addonCtx = ctx;
  ctx.router.add({ id: ROUTE_ID, path: ROUTE_PATH, render: renderPage });
  const item = ctx.sidebar.addItem({ id: ROUTE_ID, label: "BAMOSZ", icon: "chart-line-up", route: ROUTE_PATH, order: 300 });

  const auto = () => syncAll(ctx).catch((e) => ctx.api.logger.error(`BAMOSZ auto-sync: ${e.message}`));
  const first = setTimeout(auto, 15_000); // let the app settle first
  const timer = setInterval(auto, AUTO_CHECK_MS);

  ctx.onDisable(() => {
    clearTimeout(first);
    clearInterval(timer);
    item.remove();
    reactRoot?.unmount();
    reactRoot = undefined;
    rootElement = undefined;
    addonCtx = undefined;
  });
};

export default enable;
