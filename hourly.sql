BEGIN;
CREATE TABLE IF NOT EXISTS hourly_runs (
    slot timestamptz PRIMARY KEY,
    status text NOT NULL,
    detail text NOT NULL
);
CREATE TABLE IF NOT EXISTS hourly_orders (
    client_id text PRIMARY KEY,
    slot timestamptz NOT NULL REFERENCES hourly_runs(slot),
    trade_date date NOT NULL,
    symbol text NOT NULL,
    side text NOT NULL CHECK (side IN ('buy', 'sell')),
    quantity numeric NOT NULL CHECK (quantity > 0),
    limit_price numeric NOT NULL CHECK (limit_price > 0),
    recycled numeric NOT NULL CHECK (recycled >= 0),
    reason text NOT NULL,
    status text NOT NULL DEFAULT 'submission_unknown',
    broker_id text,
    filled_qty numeric NOT NULL DEFAULT 0,
    filled_value numeric NOT NULL DEFAULT 0,
    submitted_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS hourly_order_events (
    client_id text NOT NULL REFERENCES hourly_orders(client_id),
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    status text NOT NULL,
    filled_qty numeric NOT NULL,
    filled_value numeric NOT NULL
);
CREATE INDEX IF NOT EXISTS hourly_order_events_client_id ON hourly_order_events(client_id, observed_at);
GRANT SELECT, INSERT, UPDATE ON hourly_orders, hourly_runs TO worker_service;
GRANT SELECT, INSERT ON hourly_order_events TO worker_service;
GRANT SELECT ON hourly_orders, hourly_runs, hourly_order_events TO approval_service;
GRANT UPDATE (status, detail) ON orders TO approval_service;
GRANT UPDATE (status) ON hourly_orders TO approval_service;
GRANT INSERT (client_id, status, filled_qty, filled_value) ON hourly_order_events TO approval_service;
COMMIT;
