/** Where each account of the money map goes: one column for each step away from the victim. */

export type Leg = { from: string; to: string };
export type Place = { column: number; row: number };

/**
 * Money can come back to an account that it left. Such a step is drawn backwards and moves no account,
 * so every account gets a place, whatever the trail looks like. `legs` are in the order of time.
 */
export function placeAccounts(legs: Leg[], victims: Set<string>): Map<string, Place> {
  const next = new Map<string, string[]>();
  for (const { from, to } of legs) {
    next.set(from, [...(next.get(from) ?? []), to]);
    if (!next.has(to)) next.set(to, []);
  }
  const receivers = new Set(legs.map((leg) => leg.to));
  const all = [...next.keys()];
  const starts = [...all.filter((id) => victims.has(id)), ...all.filter((id) => !receivers.has(id)), ...all];

  // Walk from the victims, and note the accounts in an order in which money only moves forward.
  const state = new Map<string, "open" | "done">();
  const forward: Leg[] = [];
  const order: string[] = [];
  const visit = (id: string) => {
    state.set(id, "open");
    for (const to of next.get(id)!) {
      if (!state.has(to)) visit(to);
      if (state.get(to) === "done") forward.push({ from: id, to });
    }
    state.set(id, "done");
    order.unshift(id);
  };
  starts.forEach((id) => { if (!state.has(id)) visit(id); });

  const column = new Map(order.map((id) => [id, 0]));
  for (const id of order) {
    for (const leg of forward) if (leg.from === id) column.set(leg.to, Math.max(column.get(leg.to)!, column.get(id)! + 1));
  }
  const filled: number[] = [];
  const places = new Map<string, Place>();
  for (const id of all.sort((a, b) => column.get(a)! - column.get(b)!)) {
    const at = column.get(id)!;
    filled[at] = (filled[at] ?? 0) + 1;
    places.set(id, { column: at, row: filled[at] - 1 });
  }
  return places;
}

type Transfer = { from_key: string; target: string; stolen: number };

/** Transfers between the same two accounts share one line. It carries their sum, and keeps its parts. */
export function joinTransfers<T extends Transfer>(transfers: T[]): (T & { parts: T[] })[] {
  const lines = new Map<string, T & { parts: T[] }>();
  for (const transfer of transfers) {
    const way = `${transfer.from_key} ${transfer.target}`, line = lines.get(way);
    if (line) { line.stolen += transfer.stolen; line.parts.push(transfer); } else lines.set(way, { ...transfer, parts: [transfer] });
  }
  return [...lines.values()];
}
