import { useState } from "react";
import { api, BANKS, useLive } from "../api";
import { Loading, Tag } from "../parts/common";

export type Officer = { id: number; email: string; name: string; bank: string; status: "PENDING" | "APPROVED" | "SUSPENDED" };

/** A bank's portal is open as long as one of its officers may use it. */
function bankState(officers: Officer[]) {
  const has = (status: string) => officers.some((o) => o.status === status);
  return has("APPROVED") ? "APPROVED" : has("PENDING") ? "PENDING" : has("SUSPENDED") ? "SUSPENDED" : "NOT_SIGNED_UP";
}

export function OfficersPage() {
  const { data, error, reload } = useLive<Officer[]>("/admin/officers", 5);
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState(false);
  if (!data) return <Loading error={error} />;
  const set = async (officers: Officer[], status: string) => {
    setBusy(true);
    try { for (const o of officers) await api(`/admin/officers/${o.id}`, "PUT", { status }); setProblem(""); }
    catch (e) { setProblem((e as Error).message); }
    await reload(); setBusy(false);
  };
  return (
    <>
      <h1>Bank access</h1>
      <p className="lead">Suspending a bank closes its portal at once, for all its officers. Its cases are still handled.</p>
      {problem && <p className="error" role="alert">{problem}</p>}
      <div className="banks">{Object.entries(BANKS).map(([bank, name]) => {
        const officers = data.filter((o) => o.bank === bank);
        const state = bankState(officers), approved = officers.filter((o) => o.status === "APPROVED");
        // New officers come first, so that somebody who was suspended on purpose stays suspended.
        const pending = officers.filter((o) => o.status === "PENDING");
        const waiting = pending.length ? pending : officers.filter((o) => o.status === "SUSPENDED");
        return (
          <section key={bank} className="bank-box">
            <header><h2>{name}</h2><Tag code={state} />
              {approved.length > 0 ? <button className="quiet danger" disabled={busy} onClick={() => set(approved, "SUSPENDED")}>Suspend bank</button>
                : waiting.length > 0 && <button disabled={busy} onClick={() => set(waiting, "APPROVED")}>Approve bank</button>}
            </header>
            {!officers.length && <p className="hint">No officer has asked for access yet. Cases at this bank are handled all the same.</p>}
            <ul className="plain">{officers.map((o) => (
              <li key={o.id} className="officer"><span>{o.name}<small>{o.email}</small></span><Tag code={o.status} />
                {o.status !== "APPROVED" ? <button className="quiet" disabled={busy} onClick={() => set([o], "APPROVED")}>Approve</button>
                  : <button className="quiet danger" disabled={busy} onClick={() => set([o], "SUSPENDED")}>Suspend</button>}</li>))}</ul>
          </section>);
      })}</div>
    </>
  );
}

/** New officers, on the administrator's first page. Shows nothing when nobody waits. */
export function ApprovalBox() {
  const { data, reload } = useLive<Officer[]>("/admin/officers", 5);
  const [problem, setProblem] = useState("");
  const waiting = data?.filter((o) => o.status === "PENDING") ?? [];
  if (!waiting.length) return null;
  const approve = async (o: Officer) => {
    try { await api(`/admin/officers/${o.id}`, "PUT", { status: "APPROVED" }); setProblem(""); } catch (e) { setProblem((e as Error).message); }
    await reload();
  };
  return (
    <section className="approvals">
      <h2>{waiting.length === 1 ? "An officer is waiting for approval" : `${waiting.length} officers are waiting for approval`}</h2>
      {problem && <p className="error" role="alert">{problem}</p>}
      <ul className="plain">{waiting.map((o) => (
        <li key={o.id} className="officer"><span><b>{BANKS[o.bank]}</b>: {o.name}<small>{o.email}</small></span>
          <button onClick={() => approve(o)}>Approve {o.bank} officer</button></li>))}</ul>
    </section>
  );
}
