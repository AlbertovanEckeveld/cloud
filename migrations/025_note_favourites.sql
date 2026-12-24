-- Favourites (ADR-0006, N4d): notes kept at the top of the tree, in an
-- order of one's own. Their own table, not a column on notes: a star then
-- leaves the note's revision alone, so an editor open elsewhere gets no
-- conflict. Synced like the notes (ADR-0002): off is a tombstone, and on
-- again brings back the same row.
CREATE TABLE note_favourites (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    note_id uuid NOT NULL,
    -- From the top, from 0. Ties (two added at once) go by id.
    position integer NOT NULL CHECK (position >= 0),
    revision bigint NOT NULL,
    deleted_at timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    -- Always one of the same user's own notes, and each note at most once.
    FOREIGN KEY (owner_id, note_id) REFERENCES notes (owner_id, id)
        ON DELETE CASCADE,
    UNIQUE (owner_id, note_id)
);

CREATE TRIGGER sync BEFORE INSERT OR UPDATE ON note_favourites
    FOR EACH ROW EXECUTE FUNCTION set_sync_columns();
