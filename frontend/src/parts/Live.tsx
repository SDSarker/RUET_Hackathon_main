import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { BANKS, clock, taka, useLive, words, type Activity, type Board, type LiveRun, type Waiting } from "../api";

export const QUESTIONS: Record<string, string> = {
  SOURCE_OF_MONEY: "Where did the frozen money come from?", TRANSACTION_ID: "What is the transaction id?",
  HOW_IT_HAPPENED: "How did it happen?", AMOUNT_AND_TIME: "How much was it, and when?", RECIPIENT: "Who received the money?",
  PAYMENT_PROOF: "Can you send a proof of the payment?", POLICE_REPORT: "Can you send the police report?",
  ONE_TIME_CODE: "Which code did we send to your phone?", RECENT_ACTIVITY: "What did you last use the account for?",
};
const THINKING: Record<string, string> = {
  "read message": "reading the customer's message", "read answer": "reading the caller's answer", "answer question": "writing an answer",
  "write to caller": "writing to the caller", "check statement": "checking the statement against the records",
};
const STAGES = {
  THEFT: [["REPORTED", "Reported"], ["TRACED", "Money traced"], ["JUDGED", "Accounts judged"], ["FROZEN", "Money frozen"], ["CLOSED", "Closed"]],
  RELEASE: [["REPORTED", "Complaint read"], ["TRACED", "Being checked"], ["CLOSED", "Closed"]],
};

/** The stations of a case, filled up to where it is now. */
export function Track({ kind, activity, stopped = false }: { kind: "THEFT" | "RELEASE"; activity: Activity; stopped?: boolean }) {
  const stages = STAGES[kind];
  const found = stages.findIndex(([code]) => code === activity.stage);
  const at = found < 0 ? 1 : found;
  const skipped = (i: number) => kind === "THEFT" && activity.stage === "CLOSED" && i > 0 && i < at;
  return (
    <ol className="track" aria-label={stopped ? `Stopped when the run ended, not closed. Last step reached: ${stages[at][1]}` : `Now at: ${stages[at][1]}`}>
      {stages.map(([code, label], i) => (
        <li key={code} className={i === at ? (code === "CLOSED" || stopped ? "done" : "now") : i < at && !skipped(i) ? "done" : i < at ? "passed" : ""}
          aria-current={i === at && !stopped ? "step" : undefined}>{stopped && code === "CLOSED" ? "Stopped, not closed" : label}</li>
      ))}
    </ol>
  );
}

function waitingFor(w: Waiting): string {
  const where = w.account ? ` ${w.account}` : "", bank = w.bank ? BANKS[w.bank] ?? w.bank : "the city";
  if (w.unclear) return `Sending a request to ${bank}, no clear answer yet`;
  switch (w.type) {
    case "REQUEST_FREEZE": return `${bank} is deciding on the freeze of ${w.amount ? taka(w.amount) : "the money"} in${where}`;
    case "CONFIRM_FREEZE": return `${bank} is confirming the freeze in${where}`;
    case "ESCALATE": return `${bank} is deciding on an approval for${where || " a large freeze"}`;
    case "RELEASE_FREEZE": return `${bank} is deciding on a release`;
    case "WATCH_ACCOUNT": return `Watching${where || " an account"} for new transfers`;
    case "SEND_CODE": return "Sending a one-time code to the registered phone";
    default: return `Waiting for ${bank}: ${words(w.type).toLowerCase()}${where}`;
  }
}

/** What the service does for a case at this moment, in words. */
export function NowLine({ activity }: { activity: Activity }) {
  const { thinking, waiting, stage } = activity;
  if (stage === "CLOSED") return null;
  const asked = waiting.filter((w) => w.type === "ASK_CALLER"), others = waiting.filter((w) => w.type !== "ASK_CALLER");
  return (
    <ul className="now-line" aria-live="polite">
      {thinking && <li className="thinking"><i aria-hidden="true" />The AI is {THINKING[thinking.purpose] ?? thinking.purpose}</li>}
      {asked.map((w, i) => (
        <li key={`a${i}`} className="asking"><i aria-hidden="true" />The AI asked the caller: <q>{QUESTIONS[w.info ?? ""] ?? words(w.info ?? "")}</q>
          {w.ready_at && !w.unclear && <small>Answer expected {clock(w.ready_at)}</small>}</li>))}
      {others.map((w, i) => <li key={`o${i}`}><i aria-hidden="true" />{waitingFor(w)}</li>)}
      {!thinking && !waiting.length && <li className="watching"><i aria-hidden="true" />{stage === "FROZEN" ? "Guarding the frozen money and watching the trail" : "Checking the records every city minute"}</li>}
    </ul>
  );
}

/** The city clock. It runs on between two answers of the server. */
export function CityClock({ run }: { run: LiveRun }) {
  const [shown, setShown] = useState(run.now);
  useEffect(() => {
    if (!run.now) return;
    const heard = Date.now();
    const tick = () => {
      const ahead = ((Date.now() - heard) / 1000 / run.seconds_per_minute) * 60_000;
      const now = new Date(run.now!).getTime() + ahead;
      setShown(new Date(run.ends_at ? Math.min(now, new Date(run.ends_at).getTime()) : now).toISOString());
    };
    tick();
    const timer = setInterval(tick, 500);
    return () => clearInterval(timer);
  }, [run.now, run.ends_at, run.seconds_per_minute]);
  if (!shown) return null;
  return <time className="city-clock" aria-label={`City time ${clock(shown)}`}>{clock(shown)}</time>;
}

/** Everything the service works on right now. Refreshes every two seconds. */
export function LiveBoard({ base }: { base: "/admin" | "/bank" }) {
  const { data } = useLive<Board[]>(`${base}/live`, 2);
  if (!data) return null;
  if (!data.length) {
    return <section className="board idle"><h2>Nothing is running now</h2>
      <p>When Byte City starts a run, new messages and cases show here by themselves.</p></section>;
  }
  return <>{data.map((board) => <RunBoard key={board.run.id} board={board} base={base} />)}</>;
}

function RunBoard({ board: { run, arriving, cases }, base }: { board: Board; base: "/admin" | "/bank" }) {
  return (
    <section className="board" aria-label={`Happening now in ${run.run_id}`}>
      <header>
        <CityClock run={run} />
        <div><h2>Happening now in {run.run_id}</h2>
          <p>{cases.length} open {cases.length === 1 ? "case" : "cases"}{arriving.length > 0 && `, ${arriving.length} new ${arriving.length === 1 ? "message" : "messages"}`}
            {run.ends_at && `. The run ends at ${clock(run.ends_at)}.`}</p></div>
      </header>
      {arriving.map((m) => (
        <article key={m.id} className="arriving">
          <p><b>{m.customer}</b> wrote to {BANKS[m.bank] ?? m.bank} at {clock(m.at)}</p>
          <blockquote>{m.text}</blockquote>
          <ul className="now-line"><li className={m.thinking ? "thinking" : "watching"}><i aria-hidden="true" />
            {m.thinking ? `The AI is ${THINKING[m.thinking.purpose] ?? m.thinking.purpose}` : m.kind ? `Understood as ${words(m.kind).toLowerCase()}, no case or answer yet` : "Waiting to be read"}</li></ul>
        </article>))}
      {cases.map((c) => (
        <article key={c.id} className="running">
          <div className="running-head">
            <Link to={`${base}/cases/${c.id}`}>{c.title}</Link>
            <span>{c.case_id}{c.stolen > 0 && `, ${taka(c.frozen)} of ${taka(c.stolen)} frozen`}</span>
          </div>
          <Track kind={c.kind} activity={c.activity} />
          <NowLine activity={c.activity} />
        </article>))}
      {!cases.length && !arriving.length && <p className="quiet-line">No open case. The service is listening for customers.</p>}
    </section>
  );
}
