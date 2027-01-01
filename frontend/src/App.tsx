import { useEffect, useState } from "react";
import { Navigate, NavLink, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { ACCESS_CHANGED, api, BANKS, useLive, type Alert, type User } from "./api";
import { AlertsPage } from "./pages/AlertsPage";
import { CasePage } from "./pages/CasePage";
import { CasesPage } from "./pages/CasesPage";
import { DocumentsPage } from "./pages/DocumentsPage";
import { FailuresPage } from "./pages/FailuresPage";
import { FreezesPage } from "./pages/FreezesPage";
import { MessagesPage } from "./pages/MessagesPage";
import { NoticesPage } from "./pages/NoticesPage";
import { OfficersPage, type Officer } from "./pages/OfficersPage";
import { OverviewPage } from "./pages/OverviewPage";
import { Guard } from "./parts/common";
import { Wordmark } from "./parts/Scene";
import { SignIn, SignUp, Welcome } from "./pages/SignIn";

const ADMIN_LINKS = [["/admin", "Overview"], ["/admin/cases", "Cases"], ["/admin/messages", "Questions"], ["/admin/officers", "Bank access"], ["/admin/failures", "Failures"]];
const BANK_LINKS = [["/bank", "Cases"], ["/bank/alerts", "Alerts"], ["/bank/freezes", "Freezes"], ["/bank/notices", "Notices"], ["/bank/documents", "Documents"]];

export function App() {
  const [user, setUser] = useState<User | null>();
  useEffect(() => {
    const check = () => { api<User>("/auth/me").then(setUser, () => setUser(null)); };
    check();
    addEventListener(ACCESS_CHANGED, check);
    return () => removeEventListener(ACCESS_CHANGED, check);
  }, []);

  if (user === undefined) return <p className="loading">Loading</p>;
  if (user === null) {
    return (
      <Routes>
        <Route path="/" element={<Welcome />} />
        <Route path="/admin/*" element={<SignIn key="admin" portal="admin" onSignedIn={setUser} />} />
        <Route path="/bank/sign-up" element={<SignUp />} />
        <Route path="/bank/*" element={<SignIn key="bank" portal="bank" onSignedIn={setUser} />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    );
  }
  return <Panel user={user} onSignedOut={() => setUser(null)} />;
}

function Panel({ user, onSignedOut }: { user: User; onSignedOut: () => void }) {
  const navigate = useNavigate();
  const { pathname } = useLocation();
  const isAdmin = user.role === "ADMIN";
  const home = isAdmin ? "/admin" : "/bank";
  const signOut = async () => { await api("/auth/sign-out", "POST"); navigate(home); onSignedOut(); };
  const allowed = user.status === "APPROVED";
  return (
    <div className={`panel ${isAdmin ? "admin" : "bank"}`}>
      <header className="rail-nav">
        <p className="brand"><Wordmark /> <span>{isAdmin ? "Admin panel" : BANKS[user.bank!]}</span></p>
        {allowed && (
          <nav aria-label="Main">
            {(isAdmin ? ADMIN_LINKS : BANK_LINKS).map(([to, label]) => (
              <NavLink key={to} to={to} end={to === home}>{label}{to === "/bank/alerts" && <AlertCount />}{to === "/admin/officers" && <PendingCount />}</NavLink>
            ))}
          </nav>
        )}
        <div className="who"><span>{user.name}</span><button className="quiet" onClick={signOut}>Sign out</button></div>
      </header>
      <main><Guard key={pathname}>
        {!allowed ? <Waiting status={user.status} /> : isAdmin ? (
          <Routes>
            <Route path="/admin" element={<OverviewPage />} />
            <Route path="/admin/cases" element={<CasesPage base="/admin" />} />
            <Route path="/admin/cases/:id" element={<CasePage base="/admin" />} />
            <Route path="/admin/messages" element={<MessagesPage />} />
            <Route path="/admin/officers" element={<OfficersPage />} />
            <Route path="/admin/failures" element={<FailuresPage />} />
            <Route path="*" element={<Navigate to="/admin" replace />} />
          </Routes>
        ) : (
          <Routes>
            <Route path="/bank" element={<CasesPage base="/bank" />} />
            <Route path="/bank/cases/:id" element={<CasePage base="/bank" />} />
            <Route path="/bank/alerts" element={<AlertsPage />} />
            <Route path="/bank/freezes" element={<FreezesPage />} />
            <Route path="/bank/notices" element={<NoticesPage />} />
            <Route path="/bank/documents" element={<DocumentsPage />} />
            <Route path="*" element={<Navigate to="/bank" replace />} />
          </Routes>
        )}
      </Guard></main>
    </div>
  );
}

/** Alerts of cases that are still open. */
function AlertCount() {
  const { data } = useLive<Alert[]>("/bank/alerts", 4);
  const open = data?.filter((a) => a.case_status === "OPEN" && a.corrected_to !== "INNOCENT").length ?? 0;
  return open > 0 ? <b className="count" aria-label={`${open} in open cases`}>{open}</b> : null;
}

/** Officers who wait for the administrator. */
function PendingCount() {
  const { data } = useLive<Officer[]>("/admin/officers", 5);
  const waiting = data?.filter((o) => o.status === "PENDING").length ?? 0;
  return waiting > 0 ? <b className="count" aria-label={`${waiting} waiting for approval`}>{waiting}</b> : null;
}

function Waiting({ status }: { status: string }) {
  const suspended = status === "SUSPENDED";
  // Ask again every few seconds, so the portal opens by itself after the approval.
  useEffect(() => {
    const timer = setInterval(() => dispatchEvent(new Event(ACCESS_CHANGED)), 4000);
    return () => clearInterval(timer);
  }, []);
  return (
    <section className="notice-box">
      <h1>{suspended ? "Your access is suspended" : "Your account is waiting for approval"}</h1>
      <p>
        {suspended
          ? "Contact Golden Hour to open it again. Cases at your bank are still being handled."
          : "A Golden Hour administrator checks every new officer. This page opens your portal by itself as soon as you are approved."}
      </p>
      <button onClick={() => location.reload()}>Check again</button>
    </section>
  );
}
