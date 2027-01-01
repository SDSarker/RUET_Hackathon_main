import { useState } from "react";
import { useLive } from "../api";
import { Loading, Tag } from "../parts/common";

type Doc = { id: string; issuer: string; title: string; effective: string; replaces: string | null; body: string; has_rule: boolean; in_force: boolean };

export function DocumentsPage() {
  const { data, error } = useLive<Doc[]>("/bank/documents", 300);
  const [search, setSearch] = useState("");
  const [onlyRules, setOnlyRules] = useState(false);
  if (!data) return <Loading error={error} />;
  const wanted = search.toLowerCase();
  const shown = data.filter((d) => (!onlyRules || d.has_rule) && `${d.id} ${d.title} ${d.body}`.toLowerCase().includes(wanted));
  return (
    <>
      <div className="title-row"><h1>Bank documents</h1>
        <div className="filters">
          <label className="inline">Search<input type="search" value={search} onChange={(e) => setSearch(e.target.value)} /></label>
          <button className="chip" aria-pressed={onlyRules} onClick={() => setOnlyRules(!onlyRules)}>Freeze rules only</button>
        </div></div>
      <p className="lead">Your bank's documents and the City Banking Office's. They can be read here, not changed.</p>
      {shown.map((d) => (
        <details key={d.id} className="doc">
          <summary><b>{d.id}</b> {d.title} <small>from {d.effective}{d.replaces && `, replaces ${d.replaces}`}</small>
            {d.has_rule && d.in_force && <Tag code="FREEZE_RULE" />}{!d.in_force && <small className="urgent">Not in force</small>}</summary>
          <p className="pre">{d.body}</p>
        </details>
      ))}
    </>
  );
}
