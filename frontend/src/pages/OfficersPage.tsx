import { useState } from "react";
import { api, BANKS, useLive } from "../api";
import { Empty, Loading, Tag } from "../parts/common";

type Officer = { id: number; email: string; name: string; bank: string; status: string };

export function OfficersPage() {
  const { data, error, reload } = useLive<Officer[]>("/admin/officers", 10);
  const [problem, setProblem] = useState("");
  if (!data) return <Loading error={error} />;
  const set = async (id: number, status: string) => {
    try { await api(`/admin/officers/${id}`, "PUT", { status }); setProblem(""); reload(); } catch (e) { setProblem((e as Error).message); }
  };
  return (
    <>
      <h1>Bank access</h1>
      <p className="lead">Suspending somebody closes their portal at once. Cases at their bank are still handled.</p>
      {problem && <p className="error" role="alert">{problem}</p>}
      {!data.length ? <Empty>No officer has asked for access yet.</Empty> : (
        <div className="table-wrap"><table>
          <thead><tr><th>Officer</th><th>Bank</th><th>Access</th><th>Change</th></tr></thead>
          <tbody>{data.map((o) => (
            <tr key={o.id}><td>{o.name}<small>{o.email}</small></td><td>{BANKS[o.bank]}</td><td><Tag code={o.status} /></td>
              <td>{o.status !== "APPROVED" ? <button onClick={() => set(o.id, "APPROVED")}>Approve</button>
                : <button className="quiet danger" onClick={() => set(o.id, "SUSPENDED")}>Suspend</button>}</td></tr>))}</tbody>
        </table></div>)}
    </>
  );
}
