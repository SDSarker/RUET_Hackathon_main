import { useState, type FormEvent } from "react";
import { api, type CaseAccount } from "../api";

/** The same limits as `signals.py`: this is when the service calls an account a suspect. */
const FREEZE_AT = 5, WATCH_AT = 3, MIN_SIGNS = 2, STRONG = 2, MOST = 10;
const CLAIMS = new Set(["REPORTED", "STATEMENT", "OFFICER_CORRECTION"]);
type Points = Record<string, number>;

function verdict(points: Points) {
  const score = Object.values(points).reduce((sum, p) => sum + p, 0);
  const signs = Object.entries(points).filter(([name, p]) => p > 0 && !CLAIMS.has(name)).map(([, p]) => p);
  const suspect = score >= FREEZE_AT && signs.length >= MIN_SIGNS && Math.max(...signs) >= STRONG;
  return { score, suspect, role: suspect ? "Suspect, freeze" : score >= WATCH_AT ? "Unclear, watch only" : "Innocent, leave alone" };
}
const signed = (p: number) => (p > 0 ? `+${p}` : String(p));

/** An officer weighs the signs again. The total and the verdict follow at once, and the reason is kept with it. */
export function Challenge({ account, caseId, frozen, caseOpen, onSaved, onCancel }:
  { account: CaseAccount; caseId: number; frozen: number; caseOpen: boolean; onSaved: () => void; onCancel: () => void }) {
  const before: Points = Object.fromEntries(account.signals.map((s) => [s.name, s.points]));
  const [points, setPoints] = useState(before);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const was = verdict(before), now = verdict(points);
  const wasSuspect = account.role === "SUSPECT";
  const flipped = now.suspect !== wasSuspect;
  const move = (name: string, by: number) =>
    setPoints((p) => ({ ...p, [name]: Math.max(-MOST, Math.min(MOST, p[name] + by)) }));
  const changed = account.signals.filter((s) => points[s.name] !== s.points);

  const send = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const words = String(new FormData(event.currentTarget).get("reason")).trim();
    // The new weights also go into the reason, so they are on record next to the officer's words.
    const weights = changed.map((s) => `${s.name} ${signed(s.points)} to ${signed(points[s.name])}`).join(", ");
    setBusy(true);
    try {
      await api(`/bank/cases/${caseId}/corrections`, "POST", {
        account_id: account.account_id, should_be: now.suspect ? "SUSPECT" : "INNOCENT",
        reason: `${words} (weights: ${weights})`.slice(0, 500),
        points: account.signals.map((s) => ({ name: s.name, was: s.points, points: points[s.name] })),
      });
      onSaved();
    } catch (problem) { setError((problem as Error).message); } finally { setBusy(false); }
  };

  return (
    <form className="challenge" onSubmit={send}>
      <h3>Weigh the signs again</h3>
      <p className="hint">An account is frozen from {FREEZE_AT} points, with at least {MIN_SIGNS} signs from the bank's records, one of them worth {STRONG} or more.</p>
      <ul>{account.signals.map((s) => (
        <li key={s.name} className={points[s.name] !== s.points ? "changed" : ""}>
          <span>{s.why}{CLAIMS.has(s.name) && <small>A claim, so it never counts as a sign</small>}
            {points[s.name] !== s.points && <small>The AI gave {signed(s.points)}</small>}</span>
          <span className="stepper" role="group" aria-label={`Points for: ${s.why}`}>
            <button type="button" className="quiet" onClick={() => move(s.name, -1)} aria-label="One point less" disabled={points[s.name] <= -MOST}>−</button>
            <output>{signed(points[s.name])}</output>
            <button type="button" className="quiet" onClick={() => move(s.name, 1)} aria-label="One point more" disabled={points[s.name] >= MOST}>+</button>
          </span>
        </li>))}</ul>
      <div className="verdicts" aria-live="polite">
        <p><small>The AI decided</small><b>{was.score}</b> {wasSuspect ? "Suspect, freeze" : was.role}</p>
        <p className={now.suspect ? "bad" : "good"}><small>Your weighing</small><b>{now.score}</b> {now.role}</p>
      </div>
      <label>Why should the signs count differently?
        <textarea name="reason" rows={3} minLength={5} maxLength={280} required /></label>
      <p className="hint">{!flipped
        ? `Change the points until the result is ${wasSuspect ? "no longer a freeze" : "a freeze"}. Until then you agree with the AI.`
        : `${frozen > 0 && !now.suspect ? (caseOpen ? "The service looks at this freeze again. " : "This case is closed, so its freeze stays in place. ") : ""}Later decisions about similar accounts use your correction and show it.`}</p>
      {error && <p className="error" role="alert">{error}</p>}
      <button disabled={busy || !flipped}>Send challenge</button>
      <button type="button" className="quiet" onClick={onCancel}>Cancel</button>
      {changed.length > 0 && <button type="button" className="quiet" onClick={() => setPoints(before)}>Reset points</button>}
    </form>
  );
}
