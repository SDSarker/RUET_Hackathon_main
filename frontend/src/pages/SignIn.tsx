import { useState, type FormEvent, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { api, BANKS, type User } from "../api";

function Frame({ title, children }: { title: string; children: ReactNode }) {
  return (
    <main className="door">
      <div className="door-side">
        <p className="brand">Golden Hour</p>
        <p className="door-line">Stolen money moves between banks in minutes. This is where you see it stopped.</p>
      </div>
      <section className="door-form"><h1>{title}</h1>{children}</section>
    </main>
  );
}

function useForm(send: (form: Record<string, string>) => Promise<void>) {
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = Object.fromEntries(new FormData(event.currentTarget)) as Record<string, string>;
    setBusy(true); setError("");
    try { await send(form); } catch (problem) { setError((problem as Error).message); } finally { setBusy(false); }
  };
  return { error, busy, submit };
}

export function SignIn({ onSignedIn }: { onSignedIn: (user: User) => void }) {
  const { error, busy, submit } = useForm(async (form) => onSignedIn(await api<User>("/auth/sign-in", "POST", form)));
  return (
    <Frame title="Sign in">
      <form onSubmit={submit}>
        <label>Email<input name="email" type="email" autoComplete="username" required /></label>
        <label>Password<input name="password" type="password" autoComplete="current-password" required /></label>
        {error && <p className="error" role="alert">{error}</p>}
        <button disabled={busy}>Sign in</button>
      </form>
      <p className="aside">Fraud officer at a bank? <Link to="/sign-up">Ask for access</Link></p>
    </Frame>
  );
}

export function SignUp() {
  const [sent, setSent] = useState(false);
  const { error, busy, submit } = useForm(async (form) => { await api("/auth/sign-up", "POST", form); setSent(true); });
  if (sent) {
    return (
      <Frame title="Request sent">
        <p>An administrator will check your request. You can sign in now to see its status.</p>
        <p className="aside"><Link to="/">Go to sign in</Link></p>
      </Frame>
    );
  }
  return (
    <Frame title="Ask for access">
      <form onSubmit={submit}>
        <label>Your bank
          <select name="bank" required defaultValue="">
            <option value="" disabled>Choose a bank</option>
            {Object.entries(BANKS).map(([id, name]) => <option key={id} value={id}>{name}</option>)}
          </select>
        </label>
        <label>Full name<input name="name" autoComplete="name" minLength={2} required /></label>
        <label>Email<input name="email" type="email" autoComplete="username" required /></label>
        <label>Password, at least 8 characters
          <input name="password" type="password" autoComplete="new-password" minLength={8} required /></label>
        {error && <p className="error" role="alert">{error}</p>}
        <button disabled={busy}>Send request</button>
      </form>
      <p className="aside">Already have an account? <Link to="/">Sign in</Link></p>
    </Frame>
  );
}
