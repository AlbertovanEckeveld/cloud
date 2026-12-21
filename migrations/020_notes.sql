-- Notes (docs/adr/0002, ADR-0006): a user's own plain-text notes. Clients
-- will sync them, so they have revision and deleted_at; a deleted note keeps
-- its row (a tombstone) but loses its title and body.
CREATE TABLE notes (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    -- Upper bounds only; service.py checks the rest (one line, no control
    -- characters). Counted in characters, not bytes.
    title text NOT NULL CHECK (char_length(title) <= 200),
    body text NOT NULL CHECK (char_length(body) <= 100000),
    revision bigint NOT NULL,
    deleted_at timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

-- The list: one user's live notes, most recently changed first.
CREATE INDEX notes_owner_revision_idx ON notes (owner_id, revision DESC)
    WHERE deleted_at IS NULL;

CREATE TRIGGER sync BEFORE INSERT OR UPDATE ON notes
    FOR EACH ROW EXECUTE FUNCTION set_sync_columns();
