-- Everything the service did and why. Safe to run again on every start.

-- One play of a problem. `run_id` repeats (every new Test Runner starts at R-1), so runs have their own key.
CREATE TABLE IF NOT EXISTS runs (
    id                 BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    city_url           TEXT NOT NULL,
    run_id             TEXT NOT NULL,
    fingerprint        TEXT NOT NULL,           -- hash of the first bank token: tells two R-1s apart
    status             TEXT NOT NULL DEFAULT 'JOINING',
    starts_at          TIMESTAMPTZ,
    ends_at            TIMESTAMPTZ,
    seconds_per_minute INTEGER,
    clock_started      TIMESTAMPTZ,             -- real time when the city clock showed starts_at
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (city_url, run_id, fingerprint)
);
-- False from the end of a run until every event before the end is stored and handled without an error. It stays false when events
-- could not be read, and is tried again after a restart. Null: the run goes on, or its inbox can't be read any more.
ALTER TABLE runs ADD COLUMN IF NOT EXISTS complete BOOLEAN;

-- The inbox. An event is stored before we answer 200, and is handled afterwards.
CREATE TABLE IF NOT EXISTS events (
    run_pk       BIGINT NOT NULL REFERENCES runs(id),
    n            INTEGER NOT NULL,
    kind         TEXT NOT NULL,
    at           TIMESTAMPTZ NOT NULL,
    payload      JSONB NOT NULL,
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    handled_at   TIMESTAMPTZ,
    error        TEXT,
    PRIMARY KEY (run_pk, n)
);
CREATE INDEX IF NOT EXISTS events_unhandled ON events (run_pk, n) WHERE handled_at IS NULL;

-- Events that could belong to two runs with the same id. They wait here, and survive a restart, until that is clear.
CREATE TABLE IF NOT EXISTS unplaced_events (
    city_url    TEXT NOT NULL,
    payload     JSONB NOT NULL,
    received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- An index entry has a size limit and an event hasn't, so a repeat is recognised by its hash.
ALTER TABLE events ADD COLUMN IF NOT EXISTS waits_for TEXT;  -- why it isn't handled yet; empty once it is
ALTER TABLE unplaced_events ADD COLUMN IF NOT EXISTS reason TEXT;  -- why it has no place yet
ALTER TABLE unplaced_events DROP CONSTRAINT IF EXISTS unplaced_events_pkey;
CREATE UNIQUE INDEX IF NOT EXISTS unplaced_events_once ON unplaced_events (city_url, md5(payload::text));

CREATE TABLE IF NOT EXISTS banks_connected (
    run_pk BIGINT NOT NULL REFERENCES runs(id),
    bank   TEXT NOT NULL,
    PRIMARY KEY (run_pk, bank)
);

-- The bank library, prepared once. `rule` is the structured freeze rule read from the document, if it has one.
CREATE TABLE IF NOT EXISTS documents (
    id        TEXT PRIMARY KEY,
    issuer    TEXT NOT NULL,
    title     TEXT NOT NULL,
    issued    DATE NOT NULL,
    effective DATE NOT NULL,
    replaces  TEXT,
    body      TEXT NOT NULL,
    is_pdf    BOOLEAN NOT NULL,
    rule      JSONB,
    prepared_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- The city's own list of documents. What is in it and not in `documents` is still to be read.
CREATE TABLE IF NOT EXISTS expected_documents (
    id     TEXT PRIMARY KEY,
    issuer TEXT NOT NULL
);

-- Rule changes belong to one run only.
CREATE TABLE IF NOT EXISTS run_documents (
    run_pk    BIGINT NOT NULL REFERENCES runs(id),
    id        TEXT NOT NULL,
    withdrawn BOOLEAN NOT NULL DEFAULT false,
    document  JSONB,                            -- same shape as a row of `documents`; null when only withdrawn
    at        TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (run_pk, id)
);

CREATE TABLE IF NOT EXISTS cases (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_pk     BIGINT NOT NULL REFERENCES runs(id),
    case_id    TEXT NOT NULL,                   -- the city's id, such as K-1
    kind       TEXT NOT NULL,                   -- THEFT or RELEASE
    status     TEXT NOT NULL DEFAULT 'OPEN',
    outcome    TEXT,
    title      TEXT NOT NULL DEFAULT '',
    state      JSONB NOT NULL,                  -- the investigation, enough to resume after a restart
    banks      TEXT[] NOT NULL DEFAULT '{}',    -- banks that may see this case
    unsure     TEXT[] NOT NULL DEFAULT '{}',
    message_to_caller TEXT,
    report_to_bank    TEXT,
    opened_at  TIMESTAMPTZ NOT NULL,
    closed_at  TIMESTAMPTZ,
    UNIQUE (run_pk, case_id)
);

-- What we sent to close the case, until the city confirms it.
ALTER TABLE cases ADD COLUMN IF NOT EXISTS closing JSONB;

CREATE TABLE IF NOT EXISTS messages (
    run_pk        BIGINT NOT NULL REFERENCES runs(id),
    id            TEXT NOT NULL,
    bank          TEXT NOT NULL,
    customer_id   TEXT NOT NULL,
    payload       JSONB NOT NULL,
    understanding JSONB,
    case_pk       BIGINT REFERENCES cases(id),
    reply         TEXT,
    at            TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (run_pk, id)
);

-- The story of a case, in order. `banks` limits who sees a step; null means every bank on the case.
CREATE TABLE IF NOT EXISTS steps (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_pk     BIGINT NOT NULL REFERENCES runs(id),
    case_pk    BIGINT REFERENCES cases(id),
    message_id TEXT,
    at         TIMESTAMPTZ NOT NULL,            -- city time
    real_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    kind       TEXT NOT NULL,                   -- MESSAGE, LOOKUP, DECISION, ACTION, RESULT, ERROR, CLOSE
    title      TEXT NOT NULL,
    reason     TEXT NOT NULL DEFAULT '',
    documents  TEXT[] NOT NULL DEFAULT '{}',
    evidence   TEXT[] NOT NULL DEFAULT '{}',
    unsure     TEXT NOT NULL DEFAULT '',
    bank       TEXT,                            -- set when the step is about one bank's account
    detail     JSONB NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS steps_by_case ON steps (case_pk, id);

-- Written before the request is sent, so a crash or timeout never makes us forget or repeat it.
CREATE TABLE IF NOT EXISTS actions (
    key        TEXT PRIMARY KEY,                -- our Idempotency-Key
    run_pk     BIGINT NOT NULL REFERENCES runs(id),
    case_pk    BIGINT NOT NULL REFERENCES cases(id),
    action_id  TEXT,
    type       TEXT NOT NULL,
    request    JSONB NOT NULL,
    status     TEXT NOT NULL DEFAULT 'SENDING', -- SENDING, UNKNOWN, STARTED, DONE, FAILED
    result     JSONB,
    ready_at   TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS actions_by_id ON actions (run_pk, action_id);

CREATE TABLE IF NOT EXISTS freezes (
    run_pk     BIGINT NOT NULL REFERENCES runs(id),
    freeze_id  TEXT NOT NULL,
    case_pk    BIGINT NOT NULL REFERENCES cases(id),
    account_id TEXT NOT NULL,
    bank       TEXT NOT NULL,
    amount     INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    status     TEXT NOT NULL,
    basis      TEXT NOT NULL,
    at         TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ,
    PRIMARY KEY (run_pk, freeze_id)
);

-- Accounts the stolen money touched: drives linked cases and the money map.
CREATE TABLE IF NOT EXISTS case_accounts (
    case_pk    BIGINT NOT NULL REFERENCES cases(id),
    account_id TEXT NOT NULL,
    bank       TEXT NOT NULL,
    account_type TEXT NOT NULL DEFAULT '',
    role       TEXT NOT NULL,                   -- VICTIM, SUSPECT, UNCLEAR, INNOCENT
    stolen_in  INTEGER NOT NULL DEFAULT 0,
    stolen_left INTEGER NOT NULL DEFAULT 0,
    score      INTEGER NOT NULL DEFAULT 0,
    signals    JSONB NOT NULL DEFAULT '[]',
    PRIMARY KEY (case_pk, account_id)
);
CREATE TABLE IF NOT EXISTS case_flows (
    case_pk      BIGINT NOT NULL REFERENCES cases(id),
    ref          TEXT NOT NULL,
    from_account TEXT NOT NULL,
    to_account   TEXT NOT NULL,
    from_bank    TEXT NOT NULL,
    to_bank      TEXT NOT NULL,
    amount       INTEGER NOT NULL,
    stolen       INTEGER NOT NULL,
    at           TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (case_pk, ref)
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_pk        BIGINT REFERENCES runs(id),
    message_id    TEXT,
    case_pk       BIGINT REFERENCES cases(id),
    purpose       TEXT NOT NULL,
    model         TEXT NOT NULL,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd      NUMERIC(12, 6) NOT NULL DEFAULT 0,
    milliseconds  INTEGER NOT NULL DEFAULT 0,
    error         TEXT,
    at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Written by banks in the portal. They help to answer questions, and never allow a freeze.
CREATE TABLE IF NOT EXISTS notices (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    bank       TEXT NOT NULL,
    title      TEXT NOT NULL,
    body       TEXT NOT NULL,
    removed_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS users (
    id            BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    name          TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    role          TEXT NOT NULL CHECK (role IN ('ADMIN', 'BANK')),
    bank          TEXT,
    status        TEXT NOT NULL CHECK (status IN ('PENDING', 'APPROVED', 'SUSPENDED')),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((role = 'BANK') = (bank IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    BIGINT NOT NULL REFERENCES users(id),
    expires_at TIMESTAMPTZ NOT NULL
);

-- An officer says a decision about an account was wrong. Later, similar accounts use it.
CREATE TABLE IF NOT EXISTS corrections (
    id         BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    case_pk    BIGINT NOT NULL REFERENCES cases(id),
    account_id TEXT NOT NULL,
    bank       TEXT NOT NULL,
    was_role   TEXT NOT NULL,
    should_be  TEXT NOT NULL CHECK (should_be IN ('SUSPECT', 'INNOCENT')),
    reason     TEXT NOT NULL,
    signals    JSONB NOT NULL,                  -- the signal names seen then, to recognise a similar account
    account_type TEXT NOT NULL,
    user_id    BIGINT NOT NULL REFERENCES users(id),
    at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (case_pk, account_id)
);
ALTER TABLE corrections ADD COLUMN IF NOT EXISTS points JSONB;  -- how the officer weighed each sign: name, was, points
