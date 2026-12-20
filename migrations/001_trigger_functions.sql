-- Shared trigger functions for every table (see docs/adr/0002-offline-strategie.md).
--
-- Timestamps and revisions are set here, in the database, so no query in a
-- repo.py can forget them or let a client choose them.

-- One sequence for all synced tables: a client asks for "every change with a
-- revision above N", across tables.
CREATE SEQUENCE revision_seq AS bigint;

-- For server-managed tables (sessions, audit log, ...):
--   CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON <table>
--       FOR EACH ROW EXECUTE FUNCTION set_timestamps();
CREATE FUNCTION set_timestamps() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        NEW.created_at := now();
    ELSE
        IF NEW.id IS DISTINCT FROM OLD.id THEN
            RAISE EXCEPTION 'id is immutable';
        END IF;
        NEW.created_at := OLD.created_at;
    END IF;
    NEW.updated_at := now();
    RETURN NEW;
END;
$$;

-- For tables a client can change offline (notes, tasks, ...); they also have
-- revision and deleted_at. Delete by setting deleted_at, so the deletion gets
-- a revision and reaches clients that were offline.
--   CREATE TRIGGER sync BEFORE INSERT OR UPDATE ON <table>
--       FOR EACH ROW EXECUTE FUNCTION set_sync_columns();
CREATE FUNCTION set_sync_columns() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- Held until commit: writers to synced tables commit one at a time, so
    -- commit order equals revision order. Without it a transaction could
    -- commit revision 10 after another committed 11, and a client that had
    -- already synced up to 11 would never see 10.
    PERFORM pg_advisory_xact_lock(727002);
    -- Same timestamp rules as set_timestamps (a trigger function cannot call
    -- another one).
    IF TG_OP = 'INSERT' THEN
        NEW.created_at := now();
    ELSE
        IF NEW.id IS DISTINCT FROM OLD.id THEN
            RAISE EXCEPTION 'id is immutable';
        END IF;
        NEW.created_at := OLD.created_at;
    END IF;
    NEW.updated_at := now();
    NEW.revision := nextval('revision_seq');
    RETURN NEW;
END;
$$;
