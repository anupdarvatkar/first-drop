-- FirstDrop SQLite schema (SPEC 10, D-014). Rebuilt by `python -m app.seed --reset`.

CREATE TABLE IF NOT EXISTS drivers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS routes (
    id INTEGER PRIMARY KEY,
    driver_id TEXT NOT NULL REFERENCES drivers(id),
    date TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recipients (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    phone TEXT  -- NULL in seed data: the demo number comes from settings
);

CREATE TABLE IF NOT EXISTS recipient_prefs (
    recipient_id INTEGER PRIMARY KEY REFERENCES recipients(id),
    safe_place_allowed INTEGER NOT NULL DEFAULT 0,
    safe_place_location TEXT,
    neighbour_blocklist TEXT NOT NULL DEFAULT '[]'  -- JSON list of house numbers
);

CREATE TABLE IF NOT EXISTS parcels (
    id TEXT PRIMARY KEY,
    shop TEXT NOT NULL,
    signature_required INTEGER NOT NULL DEFAULT 0,
    age_restricted INTEGER NOT NULL DEFAULT 0,
    declared_value_eur INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS stops (
    id INTEGER PRIMARY KEY,
    route_id INTEGER NOT NULL REFERENCES routes(id),
    stop_number INTEGER NOT NULL,
    street TEXT NOT NULL,
    house_number INTEGER NOT NULL,
    city TEXT NOT NULL,
    attempt_number INTEGER NOT NULL DEFAULT 1,
    parcel_id TEXT NOT NULL REFERENCES parcels(id),
    recipient_id INTEGER NOT NULL REFERENCES recipients(id),
    UNIQUE (route_id, stop_number)
);

CREATE TABLE IF NOT EXISTS pickup_points (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    street TEXT NOT NULL,
    house_number INTEGER NOT NULL,
    city TEXT NOT NULL,
    opening_hours TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS redelivery_slots (
    id TEXT PRIMARY KEY,
    date TEXT NOT NULL,
    start TEXT NOT NULL,
    "end" TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    driver_id TEXT NOT NULL REFERENCES drivers(id),
    stop_id INTEGER NOT NULL REFERENCES stops(id),
    state TEXT NOT NULL,
    outcome TEXT,  -- JSON Selection
    decided_by TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS case_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(id),
    ts TEXT NOT NULL,
    type TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}'  -- JSON
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(id),
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,  -- "evaluate" | "validate"
    request TEXT NOT NULL DEFAULT '{}',  -- JSON (the selection, for validate)
    result TEXT NOT NULL,  -- JSON
    accepted INTEGER,  -- validate only
    trace TEXT NOT NULL  -- JSON list of RuleTrace
);

CREATE TABLE IF NOT EXISTS transcript_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(id),
    leg TEXT NOT NULL,
    speaker TEXT NOT NULL,
    text TEXT NOT NULL,
    ts TEXT NOT NULL,
    interrupted INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS turn_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT,
    leg TEXT NOT NULL,
    prompt_end_ts TEXT,
    first_token_ts TEXT,
    llm_ms INTEGER,
    tool_ms INTEGER
);

CREATE TABLE IF NOT EXISTS sms_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT REFERENCES cases(id),
    to_number TEXT NOT NULL,
    body TEXT NOT NULL,
    ts TEXT NOT NULL,
    status TEXT
);

CREATE TABLE IF NOT EXISTS rate_limits (
    key TEXT NOT NULL,
    window_start TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (key, window_start)
);
