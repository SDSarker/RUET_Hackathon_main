# Architecture

## From an event to an action

```mermaid
sequenceDiagram
  participant C as Byte City
  participant A as Event API
  participant D as Database
  participant W as Run worker
  participant G as Gemini
  C->>A: POST /events
  A->>D: store once (run, number)
  A-->>C: 200, within milliseconds
  A->>W: wake up
  W->>G: read the message
  W->>D: case, steps, signals
  W->>C: freeze request, with a key that is stored first
  C->>A: ACTION_RESULT
  W->>D: freeze, next step
```

There is one worker for each run. It handles new events, and it looks at every open case once per city minute. One look reads the state from the database and takes the next useful step. So a step that was missed, refused or interrupted is simply found again at the next look. This is also why a restart needs no special code for each situation.

## Decisions that shaped it

- **Store first, work later.** The event API only stores. A slow model or bank can never delay the answer to the city.
- **An action is stored before it is sent.** After a crash we know that it may have happened, and check before sending it again.
- **Run ids repeat.** The same run id and event number with other content means a new run, and so do a second start, a new token for a bank, or an event after the end. Old records are never mixed with new ones. When a late event could belong to either of two runs, the inbox of the newest one decides.
- **The city knows a freeze best.** Events can come late, twice or in the wrong order, so the state of a freeze is read from the city before we store it, and again before a case is closed.
- **One process.** A lock for each case prevents double work. Two runs are far below what one process can do.
- **PostgreSQL for everything.** It is the queue, the memory and the archive. No second system can disagree with it.

## Data

```mermaid
erDiagram
  runs ||--o{ events : receives
  runs ||--o{ messages : receives
  runs ||--o{ cases : has
  cases ||--o{ steps : "tells its story in"
  cases ||--o{ actions : takes
  cases ||--o{ freezes : holds
  cases ||--o{ case_accounts : follows
  cases ||--o{ case_flows : "traces money in"
  cases ||--o{ llm_calls : pays
  case_accounts ||--o| corrections : "may be corrected by"
  users ||--o{ sessions : opens
```

The full schema is in [`schema.sql`](../backend/app/schema.sql).
