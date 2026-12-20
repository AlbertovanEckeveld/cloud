-- Audit trail: who did what, when, with which outcome (docs/adr/0003).
--
-- Append-only: rows are never changed, and only deleted once they are older
-- than the retention period of one year. Written in the same transaction as
-- the action it describes (cloud.core.audit.record).

CREATE TABLE audit_events (
    id uuid PRIMARY KEY,
    -- No foreign key: an event must outlive the user it mentions.
    actor_id uuid,
    action text NOT NULL
        CHECK (length(action) <= 100 AND action ~ '^[a-z][a-z_]*(\.[a-z][a-z_]*)+$'),
    outcome text NOT NULL CHECK (outcome IN ('success', 'failure')),
    target_type text CHECK (length(target_type) <= 50),
    target_id text CHECK (length(target_id) <= 200),
    request_id text CHECK (length(request_id) <= 64),
    ip inet,
    details jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(details) = 'object'),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE INDEX audit_events_created_at_idx ON audit_events (created_at);
CREATE INDEX audit_events_actor_idx ON audit_events (actor_id, created_at);

CREATE TRIGGER timestamps BEFORE INSERT ON audit_events
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

CREATE FUNCTION protect_audit_events() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' AND OLD.created_at < now() - interval '1 year' THEN
        RETURN OLD;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'audit events are kept for one year';
    END IF;
    RAISE EXCEPTION 'audit events are append-only';
END;
$$;

CREATE TRIGGER append_only BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION protect_audit_events();

-- TRUNCATE skips row triggers, so it is refused separately.
CREATE TRIGGER no_truncate BEFORE TRUNCATE ON audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION protect_audit_events();
