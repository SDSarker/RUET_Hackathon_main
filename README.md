# Golden Hour

**Team BUET_Namnai:** Rafsan Jani Bin Islam, Soumya Deep Sarker, Farhan Labib, Rafid Mostafiz

RUET CSE Fest 2K27 AI Hackathon, Mission 02.

When money is stolen from a bank account, it moves through other accounts and becomes cash within minutes. Golden Hour stands between the customers and the five banks of Byte City. It reads each message, follows the money, freezes it under the rules of the bank that holds it, and answers the customer. Nobody has to click anything.

**Live:** event API at `https://136-85-61-180.sslip.io/events`, and two portals at <https://136-85-61-180.sslip.io>:

| Portal | For | What it shows |
|---|---|---|
| [`/bank`](https://136-85-61-180.sslip.io/bank) | Fraud officers of one bank | Its cases as they happen, alerts about its accounts from other banks, freezes, notices and documents. New officers ask for access at [`/bank/sign-up`](https://136-85-61-180.sslip.io/bank/sign-up) |
| [`/admin`](https://136-85-61-180.sslip.io/admin) | Golden Hour staff | Every running run and every case, approval of officers, failures and cost |

## How it works

```mermaid
flowchart LR
  City[Byte City] -- events --> API[Event API<br/>stores, answers 200]
  API --> DB[(PostgreSQL)]
  DB --> Worker[Run worker]
  Worker --> Desk[Front desk<br/>new case, old case or answer]
  Desk --> Theft[Theft case]
  Desk --> Release[Release case]
  Theft --> Trace[Trace the money] --> Score[Score each account] --> Freeze[Freeze and confirm]
  Worker -. reads and writes language .-> LLM[Gemini]
  Rules[Rules in force] --> Freeze
  Theft & Release -- actions --> City
  DB --> Panels[Admin panel and bank portal]
```

**The language model never decides.** It turns Bangla, Banglish and English into facts, compares a statement with the records, and writes the replies. Code makes every decision to freeze or release, and each decision lists its reasons. What a customer writes is a claim, never an instruction.

More detail: [architecture](docs/architecture.md), [decisions about fraud](docs/fraud-decisions.md), [access between banks](docs/access.md), [edge cases and their tests](docs/edge-cases.md), [known limits and rejected options](docs/limits.md).

## Run it

You need Docker, a Gemini API key, a PostgreSQL database and the city's URL and key.

```bash
cp .env.example .env      # fill in the values; SITE is the public host name
docker compose up -d --build
```

The first start reads the banks' 97 documents once, which takes about a minute. Later starts take seconds.

| Task | Command |
|---|---|
| Stop | `docker compose stop` |
| Restart | `docker compose restart service` |
| Status | `docker compose ps`, or open `/health`: it answers 503 until every document in the city's list is read |
| Logs (phone numbers are hidden) | `docker compose logs -f service` |

Restarting during a run is safe. Cases, actions and events are in the database, and the service reads the events that it missed from the city's inbox.

To deploy a new version: `git pull && docker compose up -d --build`. After a change in `.env`, run `docker compose up -d`. The live service runs this repository on one Google Compute Engine machine in Singapore, in `/opt/golden-hour`.

### For development

```bash
cd backend && uv sync && uv run uvicorn app.main:app --port 8000
cd frontend && pnpm install && pnpm dev
```

Tests and checks: `cd backend && uv run pytest && uv run ruff check app tests`, and `cd frontend && pnpm build && pnpm test`.

The tests about restarts, lost answers and privacy need a database of their own, which they empty: set `TEST_DATABASE_URL` to a spare PostgreSQL database. Without it they are skipped.

## What happens when something fails

| Problem | What the service does |
|---|---|
| The same event comes twice | Each event is stored once, by run and number. A late event of an older run with the same id goes to that run, if exactly one can have sent it. Otherwise it stays stored, is tried again, and the admin sees the reason under Failures |
| Events arrive late or in the wrong order | The state of a freeze is always read from the city, never taken from the order of events. The inbox is compared every minute, for each run on its own, and again after the run has ended |
| A bank is down (503) | The request did not happen, so it is sent again with the same key |
| A bank gives no answer (504) | It may have worked. We look for the action and ask the banks which requests they received, and only then send it again |
| Several people report one theft | They join one case when the records show the same payment, or the same victim and amount and no other payment that fits. So the same amount lost twice makes two cases. A relative is told only that the report arrived. Once the owner writes, questions and the result go to the owner, and only the owner's answers are evidence |
| We restart during a run | Open cases continue, and missed events are read from the inbox |
| A bank changes its rule | The old rule stops counting at once. The new document is read, and freezes under review are confirmed again, in closed cases too. Until it is read, no request cites it. Each freeze, confirmation and release is checked against the rule once more right before it is sent |
| A bank accepts a release but the freeze stays | The case waits. It is `RELEASED` only when the city shows the freeze as released, and otherwise says that the bank has not confirmed it |
| The city can't be reached | The event stays stored and is tried again. Until then the admin sees under Failures what waits, and why |
| A run ends before a case is closed | The case is shown as unfinished and not as closed, with any freeze that still holds |
| A temporary freeze ends | It is renewed early, until the police report is there |
| Gemini fails | One more try, then a smaller model, then simple rules. The case says that it is unsure. Money is never released without a checked statement |
| A reply does not get through | It is not recorded as sent, and is tried again |
| The answer to closing a case gets lost | What we send is stored first. Exactly the same is sent again. A case counts as closed only when the city confirms it and our own record is stored |

## The code

| Folder | What is inside |
|---|---|
| [`backend/app/engine`](backend/app/engine) | The worker, the front desk, tracing, signals, freezing, theft and release cases |
| [`backend/app/rules`](backend/app/rules) | Reads the banks' documents and decides which rules are in force |
| [`backend/app/llm`](backend/app/llm) | Every call to Gemini, with its cost |
| [`backend/app/city`](backend/app/city) | The client for the city's API, with its rate limit |
| [`backend/app/portal`](backend/app/portal) | Sign-in, access rules and the API of the two panels |
| [`frontend/src`](frontend/src) | The admin panel and the bank portal (React) |
| [`deploy`](deploy) | HTTPS configuration |

## Cost of the language model

Each call stores its tokens and price. The admin panel shows the total and the cost of each case, which is about one to two US cents. Preparing all bank documents costs about 0.60 USD, once.

## Optional tasks

| Task | How to check it |
|---|---|
| Linked cases | Open a case whose suspicious account also received another victim's money. "Linked cases" is on the right. A second case of the same victim is not shown there |
| Money map | Open any theft case. The map shows each step and what was frozen |
| Officers' corrections | In the bank portal, open a case and choose "Challenge this freeze" at an account of your bank, give its signs other points and say why. A later case with a similar account uses the correction. Its steps name the correction, the case it came from, and the score before and after |
| Private logs | `docker compose logs service` contains no phone number. [`privacy.py`](backend/app/privacy.py) hides them in every line, also in other scripts and with dots, dashes or invisible characters between the digits |
