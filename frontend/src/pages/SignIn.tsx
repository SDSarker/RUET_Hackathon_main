import { useState, type FormEvent, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { api, BANKS, type User } from "../api";
import { Scene, Wordmark } from "../parts/Scene";

export type Portal = "admin" | "bank";

const DOOR = {
  admin: { name: "Admin panel", line: "See every bank, every case, what failed and what it cost." },
  bank: { name: "Bank portal", line: "Stolen money moves between banks in minutes. This is where you see it stopped." },
};

function Frame({ portal, title, children }: { portal: Portal; title: string; children: ReactNode }) {
  return (
    <main className={`door ${portal}`}>
      <div className="door-side">
        <Scene />
        <div><Wordmark /><p className="door-name">{DOOR[portal].name}</p></div>
        <p className="door-line">{DOOR[portal].line}</p>
      </div>
      <section className="door-form"><h1>{title}</h1>{children}</section>
    </main>
  );
}

/** The front door: two portals, and each has its own sign-in. */
export function Welcome() {
  return (
    <main className="welcome">
      <div className="welcome-head"><Scene /><h1><Wordmark /></h1>
        <p>Stolen money moves between banks in minutes. This is where you see it stopped.</p></div>
      <nav aria-label="Choose your portal">
        <Link to="/bank" className="gate bank"><h2>Bank portal</h2><p>For fraud officers. Follow your bank's cases and freezes, and challenge a decision.</p><b>Enter as an officer</b></Link>
        <Link to="/admin" className="gate admin"><h2>Admin panel</h2><p>For Golden Hour staff. Approve banks, watch activity and failures, and check the cost.</p><b>Enter as an admin</b></Link>
      </nav>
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

export function SignIn({ portal, onSignedIn }: { portal: Portal; onSignedIn: (user: User) => void }) {
  const { error, busy, submit } = useForm(async (form) => {
    const user = await api<User>("/auth/sign-in", "POST", form);
    if ((user.role === "ADMIN") !== (portal === "admin")) {
      await api("/auth/sign-out", "POST");
      throw new Error(user.role === "ADMIN" ? "This is an admin account. Sign in at the admin panel." : "This is an officer's account. Sign in at the bank portal.");
    }
    onSignedIn(user);
  });
  return (
    <Frame portal={portal} title={portal === "admin" ? "Admin sign in" : "Officer sign in"}>
      <form onSubmit={submit}>
        <label>Email<input name="email" type="email" autoComplete="username" required /></label>
        <label>Password<input name="password" type="password" autoComplete="current-password" required /></label>
        {error && <p className="error" role="alert">{error}</p>}
        <button disabled={busy}>Sign in</button>
      </form>
      {portal === "bank"
        ? <p className="aside">New here? <Link to="/bank/sign-up">Ask for access</Link>. Golden Hour staff use the <Link to="/admin">admin panel</Link>.</p>
        : <p className="aside">Fraud officer at a bank? Use the <Link to="/bank">bank portal</Link>.</p>}
    </Frame>
  );
}

export function SignUp() {
  const [sent, setSent] = useState(false);
  const { error, busy, submit } = useForm(async (form) => { await api("/auth/sign-up", "POST", form); setSent(true); });
  if (sent) {
    return (
      <Frame portal="bank" title="Request sent">
        <p>An administrator will check your request. You can sign in now to see its status.</p>
        <p className="aside"><Link to="/bank">Go to sign in</Link></p>
      </Frame>
    );
  }
  return (
    <Frame portal="bank" title="Ask for access">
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
      <p className="aside">Already have an account? <Link to="/bank">Sign in</Link></p>
    </Frame>
  );
}
