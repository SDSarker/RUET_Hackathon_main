import { useState } from "react";
import { Link } from "react-router-dom";
import { BANKS, clock, taka, usd, useLive, type ListedCase } from "../api";
import { LiveBoard } from "../parts/Live";
import { caseState, Empty, Loading, SavedBar, Tag } from "../parts/common";

const VIEWS = {
  all: { label: "All", fits: () => true },
  urgent: { label: "Urgent", fits: (c: ListedCase) => c.urgent },
  open: { label: "Open", fits: (c: ListedCase) => c.status === "OPEN" },
  unsure: { label: "Unsure", fits: (c: ListedCase) => c.unsure.length > 0 },
};

export function CasesPage({ base }: { base: "/admin" | "/bank" }) {
  const { data, error } = useLive<ListedCase[]>(`${base}/cases`, 4);
  const [view, setView] = useState<keyof typeof VIEWS>("all");
  const [run, setRun] = useState("");
  if (!data) return <Loading error={error} />;
  const runs = [...new Map(data.map((c) => [c.run, c.run_id])).entries()];
  const inRun = data.filter((c) => !run || String(c.run) === run);
  const shown = inRun.filter(VIEWS[view].fits).sort((a, b) => Number(b.urgent) - Number(a.urgent) || b.id - a.id);
  const admin = base === "/admin";
  return (
    <>
      {!admin && <LiveBoard base={base} />}
      <div className="title-row">
        <h1>Cases</h1>
        <div className="filters">
          {Object.entries(VIEWS).map(([key, { label, fits }]) => (
            <button key={key} className="chip" aria-pressed={view === key} onClick={() => setView(key as keyof typeof VIEWS)}>
              {label} <b>{inRun.filter(fits).length}</b>
            </button>
          ))}
          <label className="inline">Run
            <select value={run} onChange={(e) => setRun(e.target.value)}>
              <option value="">All</option>
              {runs.map(([id, name]) => <option key={id} value={id}>{name} (no. {id})</option>)}
            </select>
          </label>
        </div>
      </div>
      {!shown.length ? <Empty>{data.length ? "No case fits this view." : "No cases yet. They appear here as soon as a customer writes."}</Empty> : (
        <div className="table-wrap"><table>
          <thead><tr>
            <th>Case</th><th>State</th><th>Banks</th><th className="num">Stolen</th><th className="num">Frozen</th><th>Opened</th>
            {admin && <th className="num">LLM cost</th>}
          </tr></thead>
          <tbody>{shown.map((c) => (
            <tr key={c.id}>
              <td className="wide">
                <Link to={`${base}/cases/${c.id}`}>{c.title}</Link>
                <small>{c.case_id} in {c.run_id}{c.unsure.length > 0 && `. Unsure: ${c.unsure[0]}`}</small>
              </td>
              <td><Tag code={caseState(c)} />{c.urgent && <small className="urgent">{c.under_review ? "Rule changed" : `Freeze ends ${clock(c.freeze_ends!)}`}</small>}</td>
              <td>{c.banks.map((b) => <abbr key={b} title={BANKS[b]}>{b}</abbr>)}</td>
              <td className="num">{c.stolen ? taka(c.stolen) : ""}</td>
              <td className="num">{c.frozen ? taka(c.frozen) : ""}{c.stolen > 0 && <SavedBar stolen={c.stolen} frozen={c.frozen} />}</td>
              <td>{clock(c.opened_at)}</td>
              {admin && <td className="num">{usd(c.cost_usd ?? 0)}</td>}
            </tr>
          ))}</tbody>
        </table></div>
      )}
    </>
  );
}
