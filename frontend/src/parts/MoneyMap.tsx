import { BANKS, taka, type CaseDetail } from "../api";
import { joinTransfers, placeAccounts } from "./mapLayout";

const BOX = { width: 168, height: 62 };
const GAP = { x: 110, y: 22 };

type Node = { key: string; account: string; bank: string; victim: boolean; cash: boolean; x: number; y: number };

/** Draws where the stolen money went, one column for each step away from the victim. */
export function MoneyMap({ data }: { data: CaseDetail }) {
  const flows = data.flows.filter((f) => f.stolen > 0);
  if (!flows.length) return null;
  // Cash leaves the banks at each account on its own, so every account gets its own box for it.
  const edges = joinTransfers(flows.map((f) => ({ ...f, target: f.to_account === "CASH" ? `cash of ${f.from_key}` : f.to_key })));
  const victims = new Set(data.accounts.filter((a) => a.role === "VICTIM").map((a) => a.key));
  const places = placeAccounts(edges.map((e) => ({ from: e.from_key, to: e.target })), victims);
  const nodes = new Map<string, Node>();
  places.forEach(({ column, row }, key) => {
    const into = edges.find((e) => e.target === key), out = edges.find((e) => e.from_key === key);
    nodes.set(key, {
      key, account: into?.to_account ?? out!.from_account, bank: into?.to_bank ?? out!.from_bank,
      victim: victims.has(key), cash: key.startsWith("cash"), x: column * (BOX.width + GAP.x), y: row * (BOX.height + GAP.y),
    });
  });
  const back = edges.some((e) => nodes.get(e.target)!.x <= nodes.get(e.from_key)!.x);
  const width = Math.max(...[...nodes.values()].map((n) => n.x)) + BOX.width;
  const height = Math.max(...[...nodes.values()].map((n) => n.y)) + BOX.height + (back ? 46 : 0);
  const most = Math.max(...edges.map((e) => e.stolen));
  const frozenIn = (key: string) => data.freezes
    .filter((f) => f.key === key && ["ACTIVE", "UNDER_REVIEW"].includes(f.status)).reduce((sum, f) => sum + f.amount, 0);

  return (
    <div className="map" tabIndex={0} role="group" aria-label="Map of the stolen money">
      <svg viewBox={`-2 -2 ${width + 4} ${height + 4}`} width={width + 4} height={height + 4}>
        {edges.map((e) => {
          const a = nodes.get(e.from_key)!, b = nodes.get(e.target)!;
          const returns = b.x <= a.x;  // money that comes back runs below the boxes
          const x1 = returns ? a.x + BOX.width / 2 : a.x + BOX.width, x2 = returns ? b.x + BOX.width / 2 : b.x;
          const y1 = a.y + BOX.height / (returns ? 1 : 2), y2 = b.y + BOX.height / (returns ? 1 : 2);
          const mid = (x1 + x2) / 2, low = Math.max(y1, y2) + 44;
          const line = returns ? `M${x1},${y1} C${x1},${low} ${x2},${low} ${x2},${y2}` : `M${x1},${y1} C${mid},${y1} ${mid},${y2} ${x2},${y2}`;
          return (
            <g key={`${e.from_key} ${e.target}`}>
              <path className={e.to_account === "CASH" ? "flow cash" : "flow"} strokeWidth={2 + (e.stolen / most) * 10}
                d={line}><title>{e.parts.map((p) => `${p.ref}: ${taka(p.stolen)}`).join("\n")}</title></path>
              <text className="flow-label" x={mid} y={returns ? low - 8 : (y1 + y2) / 2 + 4}>{e.stolen.toLocaleString("en-IN")}{e.parts.length > 1 && ` in ${e.parts.length}`}</text>
            </g>
          );
        })}
        {[...nodes.values()].map((n) => {
          const { cash, victim } = n;
          const frozen = frozenIn(n.key);
          const kind = cash ? "cash" : victim ? "victim" : frozen ? "frozen" : "";
          return (
            <g key={n.key} transform={`translate(${n.x},${n.y})`} className={`node ${kind}`}>
              <rect width={BOX.width} height={BOX.height} rx="8" />
              <text x="12" y="20" className="node-bank">{cash ? "Left the banks" : BANKS[n.bank] ?? n.bank}</text>
              <text x="12" y="37" className="node-id">{cash ? "Cash taken out" : n.account}</text>
              <text x="12" y="53" className="node-note">{frozen ? `${taka(frozen)} frozen` : victim ? "Victim" : ""}</text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}
