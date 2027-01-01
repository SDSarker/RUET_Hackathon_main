import { Link } from "react-router-dom";
import { BANKS, useLive } from "../api";
import { Empty, Loading } from "../parts/common";

type Failure = { at: string; source: string; title: string; reason: string | null; bank: string | null; case_id: string | null; case_link: number | null; run_id: string | null };

export function FailuresPage() {
  const { data, error } = useLive<Failure[]>("/admin/failures", 5);
  if (!data) return <Loading error={error} />;
  return (
    <>
      <h1>Failures</h1>
      <p className="lead">Requests, events and model calls that went wrong. The service repeats them by itself.</p>
      {!data.length ? <Empty>Nothing has failed.</Empty> : (
        <div className="table-wrap"><table>
          <thead><tr><th>When</th><th>What failed</th><th>Where</th><th>Case</th></tr></thead>
          <tbody>{data.map((f, i) => (
            <tr key={i}><td>{new Date(f.at).toLocaleTimeString("en-GB")}</td><td className="wide">{f.title}<small>{f.reason}</small></td>
              <td>{f.bank ? BANKS[f.bank] : f.source}</td>
              <td>{f.case_link ? <Link to={`/admin/cases/${f.case_link}`}>{f.case_id} in {f.run_id}</Link> : f.run_id}</td></tr>))}</tbody>
        </table></div>)}
    </>
  );
}
