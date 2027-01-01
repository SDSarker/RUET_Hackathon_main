import { useEffect, useState } from "react";
import { Navigate, NavLink, Route, Routes, useNavigate } from "react-router-dom";
import { api, BANKS, type User } from "./api";
import { CasePage } from "./pages/CasePage";
import { CasesPage } from "./pages/CasesPage";
import { DocumentsPage } from "./pages/DocumentsPage";
import { FailuresPage } from "./pages/FailuresPage";
import { FreezesPage } from "./pages/FreezesPage";
import { MessagesPage } from "./pages/MessagesPage";
import { NoticesPage } from "./pages/NoticesPage";
import { OfficersPage } from "./pages/OfficersPage";
import { OverviewPage } from "./pages/OverviewPage";
import { SignIn, SignUp } from "./pages/SignIn";

const ADMIN_LINKS = [["/", "Overview"], ["/cases", "Cases"], ["/messages", "Questions"], ["/officers", "Bank access"], ["/failures", "Failures"]];
const BANK_LINKS = [["/", "Cases"], ["/freezes", "Freezes"], ["/notices", "Notices"], ["/documents", "Documents"]];

export function App() {
  const [user, setUser] = useState<User | null>();
  useEffect(() => { api<User>("/auth/me").then(setUser, () => setUser(null)); }, []);

  if (user === undefined) return <p className="loading">Loading</p>;
  if (user === null) {
    return (
      <Routes>
        <Route path="/sign-up" element={<SignUp />} />
        <Route path="*" element={<SignIn onSignedIn={setUser} />} />
      </Routes>
    );
  }
  return <Panel user={user} onSignedOut={() => setUser(null)} />;
}

function Panel({ user, onSignedOut }: { user: User; onSignedOut: () => void }) {
  const navigate = useNavigate();
  const isAdmin = user.role === "ADMIN";
  const signOut = async () => { await api("/auth/sign-out", "POST"); navigate("/"); onSignedOut(); };
  const allowed = user.status === "APPROVED";
  return (
    <div className="panel">
      <header className="top">
        <span className="brand">Golden Hour</span>
        <span className="where">{isAdmin ? "Admin" : BANKS[user.bank!]}</span>
        {allowed && (
          <nav aria-label="Main">
            {(isAdmin ? ADMIN_LINKS : BANK_LINKS).map(([to, label]) => (
              <NavLink key={to} to={to} end={to === "/"}>{label}</NavLink>
            ))}
          </nav>
        )}
        <span className="who">{user.name}</span>
        <button className="quiet" onClick={signOut}>Sign out</button>
      </header>
      <main>
        {!allowed ? <Waiting status={user.status} /> : isAdmin ? (
          <Routes>
            <Route path="/" element={<OverviewPage />} />
            <Route path="/cases" element={<CasesPage base="/admin" />} />
            <Route path="/cases/:id" element={<CasePage base="/admin" />} />
            <Route path="/messages" element={<MessagesPage />} />
            <Route path="/officers" element={<OfficersPage />} />
            <Route path="/failures" element={<FailuresPage />} />
            <Route path="*" element={<Navigate to="/" />} />
          </Routes>
        ) : (
          <Routes>
            <Route path="/" element={<CasesPage base="/bank" />} />
            <Route path="/cases/:id" element={<CasePage base="/bank" />} />
            <Route path="/freezes" element={<FreezesPage />} />
            <Route path="/notices" element={<NoticesPage />} />
            <Route path="/documents" element={<DocumentsPage />} />
            <Route path="*" element={<Navigate to="/" />} />
          </Routes>
        )}
      </main>
    </div>
  );
}

function Waiting({ status }: { status: string }) {
  const suspended = status === "SUSPENDED";
  return (
    <section className="notice-box">
      <h1>{suspended ? "Your access is suspended" : "Your account is waiting for approval"}</h1>
      <p>
        {suspended
          ? "Contact Golden Hour to open it again. Cases at your bank are still being handled."
          : "A Golden Hour administrator checks every new officer. Reload this page after you have been approved."}
      </p>
      <button onClick={() => location.reload()}>Check again</button>
    </section>
  );
}
