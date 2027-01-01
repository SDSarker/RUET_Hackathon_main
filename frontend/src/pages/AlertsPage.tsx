import { Link } from "react-router-dom";
import { BANKS, clock, taka, useLive, type Alert } from "../api";
import { Empty, Loading, Tag } from "../parts/common";

/** The service tells a bank when a case of another bank finds a suspicious account here. */
export function AlertsPage() {
  const { data, error } = useLive<Alert[]>("/bank/alerts", 4);
  if (!data) return <Loading error={error} />;
  return (
    <>
      <h1>Alerts from other banks</h1>
      <p className="lead">When money stolen at another bank reaches a suspicious account of yours, you are told here. The victim's
        name and messages stay with their own bank.</p>
      {!data.length && <Empty>No account of yours is suspected in another bank's case.</Empty>}
      <div className="alerts">{data.map((a) => (
        <article key={`${a.case_link}-${a.account_id}`} className={`alert ${a.corrected_to === "INNOCENT" ? "settled" : ""}`}>
          <time>{clock(a.at)}<small>{a.run_id}</small></time>
          <div>
            <h2>{a.account_id} is suspicious</h2>
            <p>{taka(a.stolen_in)} reported stolen by a customer of {BANKS[a.home_bank] ?? a.home_bank} reached it.
              {" "}{a.frozen > 0 ? `${taka(a.frozen)} is frozen now.` : "Nothing is frozen there now."} It scored {a.score} points.</p>
            {a.corrected_to === "INNOCENT" && <p className="doubt">An officer of your bank challenged this.</p>}
          </div>
          <div className="alert-act">
            <Tag code={a.case_status} />
            <Link to={`/bank/cases/${a.case_link}`}>Open {a.case_id}</Link>
            <Link to={`/bank/cases/${a.case_link}?challenge=${a.account_id}`}>Challenge</Link>
          </div>
        </article>))}</div>
    </>
  );
}
