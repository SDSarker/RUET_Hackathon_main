import { Link } from "react-router-dom";
import { clock, taka, useLive, type Freeze } from "../api";
import { Empty, Loading, Tag } from "../parts/common";

export function FreezesPage() {
  const { data, error } = useLive<Freeze[]>("/bank/freezes", 4);
  if (!data) return <Loading error={error} />;
  return (
    <>
      <h1>Freezes on your accounts</h1>
      {!data.length ? <Empty>No money is frozen at your bank.</Empty> : (
        <div className="table-wrap"><table>
          <thead><tr><th>Account</th><th className="num">Amount</th><th>State</th><th>Kind</th><th>Rule</th><th>Since</th><th>Case</th><th>Decision</th></tr></thead>
          <tbody>{data.map((f) => (
            <tr key={`${f.run_id}-${f.freeze_id}`}>
              <td>{f.account_id}<small>{f.freeze_id}</small></td><td className="num">{taka(f.amount)}</td>
              <td><Tag code={f.status} /></td>
              <td>{f.kind === "TEMPORARY" && f.expires_at ? `Temporary, ends ${clock(f.expires_at)}` : "Permanent"}</td>
              <td><Link to={`/bank/cases/${f.case_link}?rule=${f.basis}`} title="Read this rule">{f.basis}</Link></td><td>{clock(f.at)}</td>
              <td><Link to={`/bank/cases/${f.case_link}`}>{f.case_id} in {f.run_id}</Link></td>
              <td>{["ACTIVE", "UNDER_REVIEW"].includes(f.status) && <Link to={`/bank/cases/${f.case_link}?challenge=${f.account_id}`}>Challenge</Link>}</td>
            </tr>))}</tbody>
        </table></div>
      )}
    </>
  );
}
