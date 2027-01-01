import { useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { BANKS, clock, taka, usd, useLive, words, type CaseAccount, type CaseDetail, type Line, type Step } from "../api";
import { caseState, Empty, Loading, Tag } from "../parts/common";
import { Challenge } from "../parts/Challenge";
import { NowLine, QUESTIONS, Track } from "../parts/Live";
import { MoneyMap } from "../parts/MoneyMap";
import { BankRules, RuleCode, RulesOfCase } from "../parts/Rules";

export function CasePage({ base }: { base: "/admin" | "/bank" }) {
  const { id } = useParams();
  const [asked] = useSearchParams();
  const { data, error, reload } = useLive<CaseDetail>(`${base}/cases/${id}`, 2);
  if (!data) return <Loading error={error} />;
  const victims = new Set(data.accounts.filter((a) => a.role === "VICTIM").map((a) => a.key));
  const returned = data.flows.filter((f) => victims.has(f.to_key)).reduce((sum, f) => sum + f.stolen, 0);
  const lost = data.flows.filter((f) => f.to_account === "CASH").reduce((sum, f) => sum + f.stolen, 0);
  const frozenIn = (key: string) => data.freezes
    .filter((f) => f.key === key && ["ACTIVE", "UNDER_REVIEW"].includes(f.status)).reduce((sum, f) => sum + f.amount, 0);
  const suspects = data.viewer_is_home ? [] : data.accounts.filter((a) => a.own && a.role === "SUSPECT");
  return (
    <RulesOfCase first={asked.get("rule") ?? undefined} base={base} caseId={data.id} key={data.id}>
      <p className="back"><Link to={base === "/admin" ? "/admin/cases" : "/bank"}>All cases</Link></p>
      <div className="title-row">
        <h1>{data.title}</h1><Tag code={caseState(data)} />
        <button className="quiet print" onClick={() => print()}>Print or save the report</button>
      </div>
      {suspects.map((a) => (
        <p key={a.key} className="alert-line"><b>Suspicious account at your bank.</b> {taka(a.stolen_in)} reported stolen at {BANKS[data.home_bank]} reached {a.account_id}.
          {" "}{frozenIn(a.key) > 0 ? `${taka(frozenIn(a.key))} is frozen.` : "Nothing is frozen there now."}</p>))}
      <div className="progress"><Track kind={data.kind} activity={data.activity} stopped={data.status === "UNFINISHED"} />{data.status === "OPEN" && <NowLine activity={data.activity} />}
        {data.status === "UNFINISHED" && <p className="doubt">The run ended before this case could be closed, so no closing report was sent. Everything that happened until then is kept below.</p>}</div>
      <dl className="facts">
        <div><dt>Case</dt><dd>{data.case_id} in {data.run_id}</dd></div>
        <div><dt>City time</dt><dd>{clock(data.opened_at)} to {data.closed_at ? clock(data.closed_at) : "now"}</dd></div>
        {data.kind === "THEFT" && <>
          <div><dt>Stolen</dt><dd>{taka(data.stolen)}</dd></div>
          <div><dt>Frozen</dt><dd>{taka(data.frozen)}</dd></div>
          {returned > 0 && <div><dt>Came back</dt><dd>{taka(returned)}</dd></div>}
          <div><dt>Taken out as cash</dt><dd>{taka(lost)}</dd></div>
        </>}
        <div><dt>LLM cost</dt><dd>{usd(data.cost_usd)}</dd></div>
      </dl>
      {data.unsure.length > 0 && (
        <section className="unsure"><h2>What the system is unsure about</h2>
          <ul>{data.unsure.map((u) => <li key={u}>{u}</li>)}</ul></section>
      )}
      <MoneyMap data={data} />
      {!data.viewer_is_home && (
        <p className="hint">This case began at {BANKS[data.home_bank]}. You see what concerns your own accounts. Names, messages
          and reasons about the other bank's customers stay with that bank, and its account numbers are shortened.</p>
      )}
      <BankRules />
      <div className="columns">
        <section>
          <h2>What happened, step by step</h2>
          <ol className="steps">{data.steps.map((s) => <StepRow key={s.id} step={s} />)}</ol>
          {!data.steps.length && <Empty>No step concerns your bank yet.</Empty>}
        </section>
        <div className="rail">
          {data.accounts.some((a) => a.role !== "VICTIM") && (
            <section><h2>Accounts on the trail</h2>
              {data.accounts.filter((a) => a.role !== "VICTIM").map((a) => (
                <AccountCard key={a.key} account={a} caseId={data.id} frozen={frozenIn(a.key)}
                  openFirst={asked.get("challenge") === a.account_id} canCorrect={base === "/bank" && a.own} onSaved={reload} />
              ))}</section>
          )}
          {data.linked.length > 0 && (
            <section><h2>Linked cases</h2>
              <ul className="plain">{data.linked.map((l) => (
                <li key={`${l.id}-${l.account_id}`}><Link to={`${base}/cases/${l.id}`}>{l.case_id}: {l.title}</Link>
                  <small>Their money also reached {l.account_id}</small></li>))}</ul></section>
          )}
          {data.freezes.length > 0 && (
            <section><h2>Freezes</h2>
              <ul className="plain">{data.freezes.map((f) => (
                <li key={f.freeze_id}>{taka(f.amount)} in {f.account_id} <Tag code={f.status} />
                  <small>{f.freeze_id}, {f.kind.toLowerCase()}, under rule <RuleCode id={f.basis} />
                    {f.expires_at && f.status === "ACTIVE" && `, ends ${clock(f.expires_at)}`}</small></li>))}</ul></section>
          )}
          {data.final_answers.length > 0 && (
            <section><h2>Final answers</h2>{data.final_answers.map((a) => (
              <article key={a.message_id} className="message">
                <p><b>To {a.to}</b> <small>{clock(a.at)}, {data.kind === "THEFT" && !a.owner ? "not the account's owner, " : ""}
                  {a.way === "CLOSED_CASE" ? "sent with the closed case" : `reply to ${a.message_id}`}</small></p>
                <p className="reply">{a.text}</p>
              </article>))}</section>
          )}
          {data.messages.length > 0 && (
            <section><h2>Conversation with the caller</h2>{data.messages.map((m) => (
              <article key={m.id} className="message">
                <p><b>{m.customer}</b> <small>{clock(m.at)}, {m.bank}{m.files > 0 && `, ${m.files} file`}</small></p>
                <blockquote>{m.text}</blockquote>
                <p className="hint">{m.summary}</p>
                {m.talk.map((line, i) => <TalkLine key={i} line={line} customer={m.customer} />)}
              </article>))}</section>
          )}
          {data.report_to_bank && <section><h2>Report to the bank</h2><p>{data.report_to_bank}</p></section>}
        </div>
      </div>
    </RulesOfCase>
  );
}

/** One turn of the conversation: the caller's words on grey, ours on green. */
function TalkLine({ line, customer }: { line: Line; customer: string }) {
  const ours = line.kind === "ASKED" || ["REPLIED", "FINAL", "CLOSED"].includes(line.kind);
  const about = words(line.info ?? "").toLowerCase();
  const label = { ASKED: "asked", AVAILABLE: about, LATER: about, NONE: about, REPLIED: "replied", FINAL: "final answer", CLOSED: "final answer" }[line.kind];
  const text = line.kind === "ASKED" ? QUESTIONS[line.info ?? ""] ?? `Asked for: ${about}`
    : line.text || (line.kind === "LATER" ? "Will send it later" : line.kind === "NONE" ? "Doesn't have it" : "");
  return (
    <div className="turn">
      <p><b>{ours ? "Golden Hour" : customer}</b> <small>{clock(line.at)}, {label}{line.files > 0 && `, ${line.files} file`}</small></p>
      {ours ? <p className="reply">{text}</p> : <blockquote>{text}</blockquote>}
    </div>
  );
}

function StepRow({ step }: { step: Step }) {
  return (
    <li className={`step ${step.kind.toLowerCase()}`}>
      <time>{clock(step.at)}</time>
      <div>
        <p className="step-title">{step.title}</p>
        {step.detail.signals?.length ? (
          <ul className="signals">{step.detail.signals.map((s) => (
            <li key={s.name}><b className={s.points > 0 ? "plus" : "minus"}>{s.points > 0 ? `+${s.points}` : s.points}</b> {s.why}</li>))}</ul>
        ) : step.reason && <p>{step.reason}</p>}
        {step.unsure && <p className="doubt">Unsure: {step.unsure}</p>}
        {(step.documents.length > 0 || step.evidence.length > 0) && (
          <p className="sources">
            {step.documents.length > 0 && <>Rule: {step.documents.map((d) => <RuleCode key={d} id={d} />)} </>}
            {step.evidence.length > 0 && <>Evidence: {step.evidence.join(", ")}</>}
          </p>
        )}
      </div>
    </li>
  );
}

function AccountCard({ account: a, caseId, frozen, canCorrect, openFirst, onSaved }:
  { account: CaseAccount; caseId: number; frozen: number; canCorrect: boolean; openFirst: boolean; onSaved: () => void }) {
  const [editing, setEditing] = useState(openFirst);
  return (
    <article className={`account ${frozen > 0 ? "frozen" : ""}`} id={a.key}>
      <p><b>{a.account_id}</b> <Tag code={a.role} />{frozen > 0 && <> <Tag code="FROZEN" /></>}</p>
      <small>{BANKS[a.bank] ?? a.bank}. Received {taka(a.stolen_in)}{frozen > 0 && `, ${taka(frozen)} frozen`}{a.score !== null && `, score ${a.score}`}</small>
      {a.corrected_to && <p className="doubt">Challenged by an officer, should be {words(a.corrected_to).toLowerCase()}: {a.correction}
        {(a.correction_points ?? []).filter((w) => w.was !== w.points).map((w) => <small key={w.name}>{words(w.name)}: {w.was} to {w.points} points</small>)}</p>}
      {canCorrect && !editing && a.signals.length > 0 && (
        <button className={frozen > 0 && !a.corrected_to ? "" : "quiet"} onClick={() => setEditing(true)}>
          {a.corrected_to ? "Change the challenge" : frozen > 0 ? "Challenge this freeze" : "Challenge this decision"}</button>)}
      {canCorrect && editing && a.signals.length > 0 && (
        <Challenge account={a} caseId={caseId} frozen={frozen} onCancel={() => setEditing(false)} onSaved={() => { setEditing(false); onSaved(); }} />)}
    </article>
  );
}
