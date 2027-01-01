import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import { BANKS, taka, useLive, words, type CaseRules, type Rule, type RuleDocument, type Terms } from "../api";
import { Tag } from "./common";

const Opened = createContext<{ open: (id: string) => void; known: Set<string>; data?: CaseRules }>({ open: () => {}, known: new Set() });

/** Loads the rules of a case, and shows one document on top of the page when its code is pressed. */
export function RulesOfCase({ base, caseId, first, children }: { base: string; caseId: number; first?: string; children: ReactNode }) {
  const { data } = useLive<CaseRules>(`${base}/cases/${caseId}/rules`, 10);
  const [shown, setShown] = useState(first);
  const document = data?.documents.find((d) => d.id === shown);
  return (
    <Opened.Provider value={{ open: setShown, known: new Set(data?.documents.map((d) => d.id)), data }}>
      {children}
      {document && <RuleDialog document={document} onClose={() => setShown(undefined)} />}
    </Opened.Provider>
  );
}

/** A rule's code, such as NB-C07. Pressing it opens the rule. */
export function RuleCode({ id }: { id: string }) {
  const { open, known } = useContext(Opened);
  if (!known.has(id)) return <b>{id}</b>;
  return <button type="button" className="rule-code" onClick={() => open(id)} title="Read this rule">{id}</button>;
}

const PROOF: Record<string, string> = {
  TRACE: "the traced transfers", ACCOUNT_CHECK: "a check of the account", STATEMENT: "the caller's statement", POLICE_REPORT: "a police report",
};
const list = (proofs: string[]) => proofs.map((p) => PROOF[p] ?? words(p).toLowerCase()).join(", ") || "nothing";

function TermsRows({ name, terms: t }: { name: string; terms: Terms }) {
  const limits = [
    t.police_report_above !== null && `Above ${taka(t.police_report_above)}, a police report too`,
    t.approval_above !== null && `Above ${taka(t.approval_above)}, the bank's approval first`,
    t.max_per_request !== null && `At most ${taka(t.max_per_request)} in one request`,
    t.single_request && "Only one request for an account in a case",
    t.minutes !== null && `Lasts ${t.minutes} minutes${t.renewable ? ", and can be renewed" : ""}`,
    t.confirm_proofs.length > 0 && `To confirm it: ${list(t.confirm_proofs)}`,
    t.confirm_police_report_above !== null && `Confirming above ${taka(t.confirm_police_report_above)} needs a police report`,
  ].filter(Boolean);
  return <div><dt>{name}</dt><dd>Needs {list(t.proofs)}{limits.length > 0 && <ul>{limits.map((l) => <li key={String(l)}>{l}</li>)}</ul>}</dd></div>;
}

function RuleTerms({ rule }: { rule: Rule }) {
  return (
    <dl className="terms">
      {rule.permanent && <TermsRows name="Permanent freeze" terms={rule.permanent} />}
      {rule.temporary && <TermsRows name="Temporary freeze" terms={rule.temporary} />}
      {rule.release_proofs.length > 0 && <div><dt>Release</dt><dd>Needs {list(rule.release_proofs)}</dd></div>}
      {rule.night_desk && <div><dt>Night desk</dt><dd>{rule.night_desk.starts} to {rule.night_desk.ends}</dd></div>}
    </dl>
  );
}

/** The freeze rules in force now at every bank on the case. */
export function BankRules() {
  const { data } = useContext(Opened);
  if (!data?.rules.length) return null;
  return (
    <section>
      <h2>Freeze rules in force now</h2>
      <div className="rule-grid">{data.rules.map((r) => (
        <article key={r.bank} className="rule">
          <h3>{BANKS[r.bank] ?? r.bank}</h3>
          <p className="codes">{r.sources.length ? r.sources.map((s) => <RuleCode key={s} id={s} />) : "No freeze rule is in force"}</p>
          <RuleTerms rule={r} />
          {r.unread.length > 0 && <p className="doubt">A new rule is being read: {r.unread.join(", ")}. Requests to this bank wait until then.</p>}
        </article>))}</div>
    </section>
  );
}

function RuleDialog({ document: d, onClose }: { document: RuleDocument; onClose: () => void }) {
  const box = useRef<HTMLDialogElement>(null);
  useEffect(() => { box.current?.showModal(); }, []);
  return (
    <dialog ref={box} className="rule-dialog" onClose={onClose} onClick={(e) => e.target === box.current && box.current.close()} aria-labelledby="rule-title">
      <div className="rule-body">
        <header><div><h2 id="rule-title">{d.id}: {d.title}</h2>
          <p className="hint">{d.issuer === "CITY" ? "City Banking Office" : BANKS[d.issuer] ?? d.issuer}, from {d.effective}{d.replaces && `, replaces ${d.replaces}`}</p></div>
          <button className="quiet" onClick={() => box.current?.close()}>Close</button></header>
        <p>{d.in_force ? <Tag code="IN_FORCE" /> : <Tag code="NOT_IN_FORCE" />}</p>
        {d.rule && <><h3>What the service reads in it</h3><RuleTerms rule={d.rule} /></>}
        {d.body !== null ? <><h3>The document</h3><p className="pre document">{d.body}</p></>
          : <p className="hint">The full text stays with {BANKS[d.issuer] ?? d.issuer}. You see the terms that freezes in this case follow.</p>}
      </div>
    </dialog>
  );
}
