import { useCallback, useEffect, useRef, useState } from "react";

export type User = { id: number; email: string; name: string; role: "ADMIN" | "BANK"; bank: string | null; status: string };
export type Signal = { name: string; points: number; why: string };
export type ListedCase = {
  id: number; case_id: string; kind: "THEFT" | "RELEASE"; status: string; outcome: string | null; title: string;
  banks: string[]; unsure: string[]; opened_at: string; closed_at: string | null; run: number; run_id: string;
  stolen: number; frozen: number; freeze_ends: string | null; under_review: boolean; urgent: boolean;
  home_bank: string; cost_usd?: number;
};
export type Step = {
  id: number; at: string; kind: string; title: string; reason: string; documents: string[]; evidence: string[];
  unsure: string; bank: string | null; detail: { signals?: Signal[] };
};
export type CaseAccount = {
  key: string; account_id: string; bank: string; role: string; stolen_in: number; stolen_left: number; score: number | null;
  signals: Signal[]; own: boolean; corrected_to: string | null; correction: string | null; correction_points: { name: string; was: number; points: number }[] | null;
};
export type Flow = {
  ref: string; from_account: string; to_account: string; from_key: string; to_key: string; from_bank: string; to_bank: string; amount: number;
  stolen: number; at: string;
};
export type Freeze = {
  freeze_id: string; account_id: string; key?: string; bank: string; amount: number; kind: string; status: string; basis: string;
  at: string; expires_at: string | null; case_id?: string; case_link?: number; run_id?: string;
};
export type Line = { at: string; kind: "ASKED" | "AVAILABLE" | "LATER" | "NONE" | "REPLIED" | "FINAL" | "CLOSED"; info: string | null; text: string; files: number };
export type Waiting = { type: string; info: string | null; bank: string | null; amount: number | null; account: string | null; ready_at: string | null; unclear: boolean };
/** What is happening to an open case at this moment. */
export type Activity = {
  stage: "REPORTED" | "TRACED" | "JUDGED" | "FROZEN" | "CLOSED"; waiting: Waiting[];
  thinking: { purpose: string; seconds: number } | null;
};
export type LiveRun = { id: number; run_id: string; now: string | null; starts_at: string; ends_at: string | null; seconds_per_minute: number };
export type Board = {
  run: LiveRun; cases: (ListedCase & { activity: Activity })[];
  arriving: { id: string; bank: string; at: string; text: string; customer: string; kind: string | null; thinking: Activity["thinking"] }[];
};
export type Terms = {
  cite: string; proofs: string[]; police_report_above: number | null; approval_above: number | null; max_per_request: number | null;
  single_request: boolean; minutes: number | null; renewable: boolean; confirm_proofs: string[]; confirm_police_report_above: number | null;
};
export type Rule = {
  permanent: Terms | null; temporary: Terms | null; release_proofs: string[]; night_desk: { starts: string; ends: string } | null;
};
export type BankRule = Rule & { bank: string; release_cite: string | null; sources: string[]; unread: string[] };
export type RuleDocument = {
  id: string; issuer: string; title: string; effective: string; replaces: string | null; in_force: boolean; body: string | null; rule: Rule | null;
};
export type CaseRules = { today: string; rules: BankRule[]; documents: RuleDocument[] };
export type Alert = {
  case_link: number; case_id: string; case_status: string; run_id: string; account_id: string; stolen_in: number; score: number;
  home_bank: string; corrected_to: string | null; frozen: number; at: string;
};
export type CaseDetail = ListedCase & {
  activity: Activity;
  viewer_is_home: boolean; cost_usd: number; llm_calls: number;
  final_answers: { message_id: string; to: string; owner: boolean; at: string; way: "CLOSED_CASE" | "DIRECT_REPLY"; text: string }[];
  report_to_bank: string | null; steps: Step[]; accounts: CaseAccount[]; flows: Flow[]; freezes: Freeze[];
  messages: { id: string; bank: string; at: string; text: string; customer: string; summary: string; reply: string | null; files: number; talk: Line[] }[];
  linked: { id: number; case_id: string; title: string; account_id: string }[];
};

export const BANKS: Record<string, string> = {
  BCB: "Byte City Bank", DOEL: "Doel Wallet", NEON: "Neon Bank", OHB: "Old Harbour Bank", SKY: "Skyline Bank",
};

export const ACCESS_CHANGED = "golden-hour-access-changed";

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message); }
}

export async function api<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  const response = await fetch(`/api${path}`, {
    method,
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    // The session ended, or an administrator changed this person's access: the panel checks who is here again.
    if ((response.status === 401 || response.status === 403) && !path.startsWith("/auth/")) dispatchEvent(new Event(ACCESS_CHANGED));
    const detail = data?.detail;
    const message = typeof detail === "string" ? detail : detail?.[0]?.msg ?? "The service did not answer. Try again.";
    throw new ApiError(response.status, message);
  }
  return data as T;
}

/** Loads data and keeps it fresh. Old data stays on the page while new data is on its way. */
export function useLive<T>(path: string, everySeconds = 5) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState<ApiError>();
  const current = useRef(path);
  const asked = useRef(0), shown = useRef(0);
  current.current = path;
  const reload = useCallback(async () => {
    const turn = ++asked.current;
    // An answer that comes after a newer one, or after another page was opened, is old and is not shown.
    const isOld = () => current.current !== path || turn < shown.current;
    try {
      const fresh = await api<T>(path);
      if (isOld()) return;
      shown.current = turn; setData(fresh); setError(undefined);
    } catch (problem) {
      if (isOld()) return;
      shown.current = turn;
      setError(problem as ApiError);
      if ([401, 403].includes((problem as ApiError).status)) setData(undefined);  // no longer allowed to see it
    }
  }, [path]);
  useEffect(() => {
    setData(undefined);
    reload();
    const timer = setInterval(() => document.visibilityState === "visible" && reload(), everySeconds * 1000);
    return () => clearInterval(timer);
  }, [reload, everySeconds]);
  return { data, error, reload };
}

export const taka = (amount: number) => `${amount.toLocaleString("en-IN")} Tk`;
export const usd = (amount: number) => `$${amount.toFixed(amount < 1 ? 4 : 2)}`;
/** City time is always Dhaka time, wherever the officer sits. */
export const clock = (at: string) =>
  new Date(at).toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", timeZone: "Asia/Dhaka" });
export const words = (code: string) => code.charAt(0) + code.slice(1).toLowerCase().replaceAll("_", " ");
