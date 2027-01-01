import { Component, type ReactNode } from "react";
import { words, type ApiError, type ListedCase } from "../api";

/** One broken part must not take the whole portal away. */
export class Guard extends Component<{ children: ReactNode }, { broken: boolean }> {
  state = { broken: false };
  static getDerivedStateFromError() { return { broken: true }; }
  render() {
    return this.state.broken ? (
      <section className="notice-box"><h1>This page could not be shown</h1>
        <p>The cases are still being handled. Reload the page to try again.</p>
        <button onClick={() => location.reload()}>Reload</button></section>) : this.props.children;
  }
}

export function Loading({ error }: { error?: ApiError }) {
  return <p className="loading" role={error ? "alert" : undefined}>{error ? error.message : "Loading"}</p>;
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="empty">{children}</p>;
}

const TONE: Record<string, string> = {
  RECOVERED: "good", RELEASED: "good", PARTIAL: "warn", LOST: "bad", OPEN: "live", UNFINISHED: "bad",
  SUSPECT: "bad", UNCLEAR: "warn", INNOCENT: "good", ACTIVE: "good", UNDER_REVIEW: "warn", LAPSED: "bad",
  PENDING: "warn", APPROVED: "good", SUSPENDED: "bad", RUNNING: "live", TEMPORARY: "warn",
  FROZEN: "good", IN_FORCE: "good", NOT_IN_FORCE: "bad", OPEN_PORTAL: "good",
};
export function Tag({ code }: { code: string }) {
  return <span className={`tag ${TONE[code] ?? ""}`}>{words(code)}</span>;
}

/** How much of the stolen money is frozen. */
export function SavedBar({ stolen, frozen }: { stolen: number; frozen: number }) {
  const share = stolen ? Math.min(100, Math.round((frozen / stolen) * 100)) : 0;
  return (
    <span className="saved" role="img" aria-label={`${share}% of the stolen money is frozen`}>
      <span style={{ width: `${share}%` }} />
    </span>
  );
}

export const caseState = (c: ListedCase) =>
  c.status === "CLOSED" && c.outcome ? c.outcome : c.status;
