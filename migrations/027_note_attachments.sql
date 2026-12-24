-- Attachments of notes (ADR-0006, N5): the file is an object in the notes
-- bucket under the row's id (ADR-0005); name, type and owner are here. Synced
-- like the notes (ADR-0002): a deleted attachment leaves a tombstone.
CREATE TABLE note_attachments (
    id uuid PRIMARY KEY,  -- also the object's key: chosen by the server
    owner_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    note_id uuid NOT NULL,
    -- Upper bound only; service.py cleans the rest. Shown, never a path.
    name text NOT NULL CHECK (char_length(name) <= 200),
    -- What the server found in the first bytes, never what the upload said.
    content_type text NOT NULL CHECK (content_type IN (
        'image/png', 'image/jpeg', 'image/gif', 'image/webp',
        'application/octet-stream'
    )),
    size bigint NOT NULL CHECK (size >= 0),
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    revision bigint NOT NULL,
    deleted_at timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    -- An attachment is always of a note of the same user.
    FOREIGN KEY (owner_id, note_id) REFERENCES notes (owner_id, id) ON DELETE CASCADE,
    -- A live attachment has a name; a tombstone keeps nothing of it.
    CHECK (deleted_at IS NOT NULL OR char_length(btrim(name)) >= 1)
);

-- One name once per note, whatever the case: ![[name]] must find one (N5b).
CREATE UNIQUE INDEX note_attachments_name_idx
    ON note_attachments (note_id, lower(name)) WHERE deleted_at IS NULL;

-- The total one stores, for the limit per user.
CREATE INDEX note_attachments_owner_idx
    ON note_attachments (owner_id) WHERE deleted_at IS NULL;

CREATE TRIGGER sync BEFORE INSERT OR UPDATE ON note_attachments
    FOR EACH ROW EXECUTE FUNCTION set_sync_columns();
