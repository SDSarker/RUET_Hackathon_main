import { BANKS, clock, usd, useLive, words } from "../api";
import { Empty, Loading } from "../parts/common";

type Answered = { id: string; bank: string; at: string; reply: string | null; text: string; customer: string; kind: string | null; run_id: string; run: number; cost_usd: number };

export function MessagesPage() {
  const { data, error } = useLive<Answered[]>("/admin/messages", 5);
  if (!data) return <Loading error={error} />;
  return (
    <>
      <h1>Questions</h1>
      <p className="lead">Messages without a case: questions that were answered, and reports that are still being read.</p>
      {!data.length && <Empty>No questions yet.</Empty>}
      <div className="grid">{data.map((m) => (
        <article key={`${m.run}-${m.id}`} className="message card">
          <p><b>{m.customer}</b> <small>{BANKS[m.bank]}, {clock(m.at)} in {m.run_id}, {m.kind ? words(m.kind).toLowerCase() : "not read yet"}, {usd(m.cost_usd)}</small></p>
          <blockquote>{m.text}</blockquote>
          {m.reply ? <p className="reply">{m.reply}</p> : <p className="hint">Not answered yet</p>}
        </article>))}</div>
    </>
  );
}
