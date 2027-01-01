import { useState, type FormEvent } from "react";
import { api, useLive } from "../api";
import { Empty, Loading } from "../parts/common";

type Notice = { id: number; title: string; body: string; updated_at: string };

export function NoticesPage() {
  const { data, error, reload } = useLive<Notice[]>("/bank/notices", 30);
  const [editing, setEditing] = useState<number>();
  const [problem, setProblem] = useState("");
  if (!data) return <Loading error={error} />;
  const attempt = async (work: () => Promise<unknown>) => {
    try { await work(); setProblem(""); setEditing(undefined); await reload(); return true; }
    catch (e) { setProblem((e as Error).message); return false; }
  };
  return (
    <>
      <h1>Notices</h1>
      <p className="lead">Short news for your customers, such as new opening hours. The next answer to a customer already uses
        what you write here. Notices only answer questions. They can never allow a freeze.</p>
      {problem && <p className="error" role="alert">{problem}</p>}
      <div className="columns even">
        <section>
          <h2>Add a notice</h2>
          <NoticeForm label="Add notice" onSave={(form) => attempt(() => api("/bank/notices", "POST", form))} />
        </section>
        <section>
          <h2>In use now</h2>
          {!data.length && <Empty>No notices yet.</Empty>}
          {data.map((n) => editing === n.id ? (
            <NoticeForm key={n.id} label="Replace notice" start={n} onCancel={() => setEditing(undefined)}
              onSave={(form) => attempt(() => api(`/bank/notices/${n.id}`, "PUT", form))} />
          ) : (
            <article key={n.id} className="account">
              <p><b>{n.title}</b></p><p className="pre">{n.body}</p>
              <button className="quiet" onClick={() => setEditing(n.id)}>Edit</button>
              <button className="quiet danger" onClick={() => confirm(`Remove "${n.title}"?`) && attempt(() => api(`/bank/notices/${n.id}`, "DELETE"))}>Remove</button>
            </article>
          ))}
        </section>
      </div>
    </>
  );
}

function NoticeForm({ label, start, onSave, onCancel }:
  { label: string; start?: Notice; onSave: (form: object) => Promise<boolean>; onCancel?: () => void }) {
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = event.currentTarget;
    if (await onSave(Object.fromEntries(new FormData(form)))) form.reset();
  };
  return (
    <form onSubmit={submit}>
      <label>Title<input name="title" defaultValue={start?.title} minLength={2} maxLength={150} required /></label>
      <label>Text, in Bangla or English<textarea name="body" defaultValue={start?.body} rows={4} minLength={2} maxLength={3000} required /></label>
      <button>{label}</button> {onCancel && <button type="button" className="quiet" onClick={onCancel}>Cancel</button>}
    </form>
  );
}
