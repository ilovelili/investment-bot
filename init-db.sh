#!/bin/sh
set -eu
psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
    -v mcp_pw="$MCP_DB_PASSWORD" -v owner_pw="$OWNER_DB_PASSWORD" -v worker_pw="$WORKER_DB_PASSWORD" <<'SQL'
CREATE ROLE mcp_service LOGIN PASSWORD :'mcp_pw';
CREATE ROLE approval_service LOGIN PASSWORD :'owner_pw';
CREATE ROLE worker_service LOGIN PASSWORD :'worker_pw';
CREATE TABLE controls (
    id int PRIMARY KEY CHECK (id = 1),
    paused boolean NOT NULL DEFAULT true
);
INSERT INTO controls (id) VALUES (1);
CREATE TABLE snapshots (
    name text PRIMARY KEY,
    data jsonb NOT NULL,
    refreshed_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE proposals (
    id uuid PRIMARY KEY,
    symbol text NOT NULL,
    side text NOT NULL CHECK (side IN ('buy', 'sell')),
    quantity int NOT NULL CHECK (quantity > 0),
    limit_price numeric(12,2) NOT NULL CHECK (limit_price > 0),
    rationale text NOT NULL,
    quote_timestamp timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL DEFAULT now() + interval '5 minutes'
);
CREATE TABLE decisions (
    proposal_id uuid PRIMARY KEY REFERENCES proposals(id),
    approved boolean NOT NULL,
    decided_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE orders (
    proposal_id uuid PRIMARY KEY REFERENCES proposals(id),
    status text NOT NULL DEFAULT 'queued',
    submission_at timestamptz,
    broker_order_id text,
    filled_qty numeric NOT NULL DEFAULT 0,
    filled_avg_price numeric,
    cancel_requested boolean NOT NULL DEFAULT false,
    detail text
);
CREATE TABLE audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    proposal_id uuid REFERENCES proposals(id),
    event text NOT NULL,
    data jsonb NOT NULL DEFAULT '{}',
    recorded_at timestamptz NOT NULL DEFAULT now()
);
GRANT SELECT ON snapshots, proposals, decisions TO mcp_service, approval_service, worker_service;
GRANT SELECT (proposal_id, status, broker_order_id, filled_qty, filled_avg_price, detail)
  ON orders TO mcp_service;
GRANT INSERT (id, symbol, side, quantity, limit_price, rationale, quote_timestamp)
  ON proposals TO mcp_service;
GRANT SELECT ON controls, orders TO approval_service, worker_service;
GRANT UPDATE (paused) ON controls TO approval_service, worker_service;
GRANT INSERT ON decisions TO approval_service;
GRANT INSERT (proposal_id), UPDATE (cancel_requested) ON orders TO approval_service;
GRANT INSERT, UPDATE ON snapshots TO worker_service;
GRANT UPDATE ON orders TO worker_service;
CREATE FUNCTION audit_proposal() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    INSERT INTO public.audit (proposal_id, event) VALUES (NEW.id, 'proposed');
    RETURN NEW;
END;
$$;
CREATE TRIGGER audit_proposal AFTER INSERT ON proposals
FOR EACH ROW EXECUTE FUNCTION audit_proposal();
REVOKE EXECUTE ON FUNCTION audit_proposal() FROM PUBLIC;
GRANT INSERT ON audit TO approval_service, worker_service;
SQL
