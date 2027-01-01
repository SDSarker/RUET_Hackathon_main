import { BANKS, taka, type CaseDetail } from "../api";

const BOX = { width: 168, height: 62 };
const GAP = { x: 110, y: 22 };

type Node = { id: string; bank: string; column: number; row: number; x: number; y: number };

/** Draws where the stolen money went, one column for each step away from the victim. */
export function MoneyMap({ data }: { data: CaseDetail }) {
  const flows = data.flows.filter((f) => f.stolen > 0);
  if (!flows.length) return null;
  const cashId = (from: string) => `CASH from ${from}`;
  const edges = flows.map((f) => ({ ...f, target: f.to_account === "CASH" ? cashId(f.from_account) : f.to_account }));

  const receivers = new Set(edges.map((e) => e.target));
  const column = new Map<string, number>();
  edges.forEach((e) => { if (!receivers.has(e.from_account)) column.set(e.from_account, 0); });
  for (let pass = 0; pass < edges.length; pass++) {
    edges.forEach((e) => {
      const from = column.get(e.from_account);
      if (from !== undefined && (column.get(e.target) ?? 0) < from + 1 && from < 8) column.set(e.target, from + 1);
    });
  }
  const filled: number[] = [];
  const nodes = new Map<string, Node>();
  [...column].sort((a, b) => a[1] - b[1]).forEach(([id, col]) => {
    const row = (filled[col] = (filled[col] ?? 0) + 1) - 1;
    const edge = edges.find((e) => e.target === id);
    const bank = edge?.to_bank ?? edges.find((e) => e.from_account === id)!.from_bank;
    nodes.set(id, { id, bank, column: col, row, x: col * (BOX.width + GAP.x), y: row * (BOX.height + GAP.y) });
  });
  const width = filled.length * (BOX.width + GAP.x) - GAP.x;
  const height = Math.max(...filled) * (BOX.height + GAP.y) - GAP.y;
  const most = Math.max(...edges.map((e) => e.stolen));
  const frozenIn = (id: string) => data.freezes
    .filter((f) => f.account_id === id && ["ACTIVE", "UNDER_REVIEW"].includes(f.status)).reduce((sum, f) => sum + f.amount, 0);

  return (
    <div className="map" tabIndex={0} role="group" aria-label="Map of the stolen money">
      <svg viewBox={`-2 -2 ${width + 4} ${height + 4}`} width={width + 4} height={height + 4}>
        {edges.map((e) => {
          const a = nodes.get(e.from_account), b = nodes.get(e.target);
          if (!a || !b) return null;
          const x1 = a.x + BOX.width, y1 = a.y + BOX.height / 2, x2 = b.x, y2 = b.y + BOX.height / 2, mid = (x1 + x2) / 2;
          return (
            <g key={e.ref}>
              <path className={e.to_account === "CASH" ? "flow cash" : "flow"} strokeWidth={2 + (e.stolen / most) * 10}
                d={`M${x1},${y1} C${mid},${y1} ${mid},${y2} ${x2},${y2}`}><title>{`${e.ref}: ${taka(e.stolen)}`}</title></path>
              <text className="flow-label" x={mid} y={(y1 + y2) / 2 + 4}>{e.stolen.toLocaleString("en-IN")}</text>
            </g>
          );
        })}
        {[...nodes.values()].map((n) => {
          const cash = n.id.startsWith("CASH");
          const frozen = frozenIn(n.id);
          const kind = cash ? "cash" : n.column === 0 ? "victim" : frozen ? "frozen" : "";
          return (
            <g key={n.id} transform={`translate(${n.x},${n.y})`} className={`node ${kind}`}>
              <rect width={BOX.width} height={BOX.height} rx="8" />
              <text x="12" y="20" className="node-bank">{cash ? "Left the banks" : BANKS[n.bank] ?? n.bank}</text>
              <text x="12" y="37" className="node-id">{cash ? "Cash taken out" : n.id}</text>
              <text x="12" y="53" className="node-note">{frozen ? `${taka(frozen)} frozen` : n.column === 0 ? "Victim" : ""}</text>
            </g>
          );
        })}
      </svg>
    </div>
  );
}
