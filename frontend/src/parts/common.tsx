import type { ReactNode } from "react";
import { words, type ApiError, type ListedCase } from "../api";

export function Loading({ error }: { error?: ApiError }) {
  return <p className="loading" role={error ? "alert" : undefined}>{error ? error.message : "Loading"}</p>;
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="empty">{children}</p>;
}

const TONE: Record<string, string> = {
  RECOVERED: "good", RELEASED: "good", PARTIAL: "warn", LOST: "bad", OPEN: "live", UNFINISHED: "bad",
  FROZEN_AND_GUARDED: "good", SUSPECT: "bad", UNCLEAR: "warn", INNOCENT: "good", ACTIVE: "good", UNDER_REVIEW: "warn", LAPSED: "bad",
  PENDING: "warn", APPROVED: "good", SUSPENDED: "bad", RUNNING: "live", TEMPORARY: "warn",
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
  c.status === "CLOSED" && c.outcome ? c.outcome : c.status === "OPEN" && c.on_guard ? "FROZEN_AND_GUARDED" : c.status;
