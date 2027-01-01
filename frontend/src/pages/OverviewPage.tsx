import { Link } from "react-router-dom";
import { BANKS, taka, usd, useLive } from "../api";
import { LiveBoard } from "../parts/Live";
import { ApprovalBox } from "./OfficersPage";
import { Empty, Loading, Tag } from "../parts/common";

type Overview = {
  documents: number;
  runs: { id: number; run_id: string; status: string; messages: number; events: number; events_failed: number; events_waiting: number; events_unclear: number; incomplete: boolean; cases: number; open_cases: number; frozen: number; cost_usd: number }[];
  banks: { bank: string; cases: number; freezes: number; frozen: number; failures: number }[];
  cost: { total_usd: number; calls: number; failed: number; preparation_usd: number };
  cost_by_purpose: { purpose: string; model: string; calls: number; cost_usd: number; milliseconds: number }[];
};

/** What is not fine about the events of a run. Nothing to say is the usual case. */
const eventState = (r: Overview["runs"][number]) =>
  [[r.events_waiting, "waiting"], [r.events_failed, "failed"], [r.events_unclear, "of unclear origin"]]
    .filter(([n]) => n).map(([n, what]) => `${n} ${what}`).join(", ");

export function OverviewPage() {
  const { data, error } = useLive<Overview>("/admin/overview", 5);
  if (!data) return <Loading error={error} />;
  const { cost } = data;
  return (
    <>
      <ApprovalBox />
      <LiveBoard base="/admin" />
      <h1>Overview</h1>
      {data.documents > 0 ? <p className="lead">{data.documents} bank documents are loaded.</p> : (
        <p className="error" role="alert">No bank documents are loaded, so nothing can be frozen. The service tries again every minute.</p>)}
      <h2>Runs</h2>
      {!data.runs.length ? <Empty>No run yet. Banks connect here when Byte City starts one.</Empty> : (
        <div className="table-wrap"><table>
          <thead><tr><th>Run</th><th>State</th><th className="num">Events</th><th className="num">Messages</th><th className="num">Cases</th><th className="num">Still open</th><th className="num">Frozen</th><th className="num">LLM cost</th></tr></thead>
          <tbody>{data.runs.slice(0, 10).map((r) => (
            <tr key={r.id}><td>{r.run_id}<small>no. {r.id}</small></td><td><Tag code={r.status} />{r.incomplete && <small>Events are missing</small>}</td>
              <td className="num">{r.events}<small>{eventState(r)}</small></td><td className="num">{r.messages}</td>
              <td className="num">{r.cases}</td><td className="num">{r.open_cases}</td><td className="num">{taka(r.frozen)}</td><td className="num">{usd(r.cost_usd)}</td></tr>))}</tbody>
        </table></div>)}
      <h2>Banks</h2>
      <div className="table-wrap"><table>
        <thead><tr><th>Bank</th><th className="num">Cases</th><th className="num">Freezes in force</th><th className="num">Frozen</th><th className="num">Failed requests</th></tr></thead>
        <tbody>{data.banks.map((b) => (
          <tr key={b.bank}><td>{BANKS[b.bank]}</td><td className="num">{b.cases}</td><td className="num">{b.freezes}</td><td className="num">{taka(b.frozen)}</td>
            <td className="num">{b.failures ? <Link to="/admin/failures">{b.failures}</Link> : 0}</td></tr>))}</tbody>
      </table></div>
      <h2>Language model cost</h2>
      <p className="lead">{usd(cost.total_usd)} in all for {cost.calls} calls, {cost.failed} of them failed. {usd(cost.preparation_usd)} of it
        prepared the bank documents, once. Costs of single cases are on the <Link to="/admin/cases">case list</Link>.</p>
      <div className="table-wrap"><table>
        <thead><tr><th>Used for</th><th>Model</th><th className="num">Calls</th><th className="num">Average time</th><th className="num">Cost</th></tr></thead>
        <tbody>{data.cost_by_purpose.map((p) => (
          <tr key={p.purpose + p.model}><td>{p.purpose}</td><td>{p.model}</td><td className="num">{p.calls}</td>
            <td className="num">{(p.milliseconds / 1000).toFixed(1)} s</td><td className="num">{usd(p.cost_usd)}</td></tr>))}</tbody>
      </table></div>
    </>
  );
}
