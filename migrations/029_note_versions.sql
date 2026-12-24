-- Versions of a note (ADR-0006, N6a): its text as it was, kept now and then
-- while it is edited, and before anything else rewrites it, so it can be
-- put back. Only the text: a title is changed by renaming, which rewrites
-- links elsewhere. Server-side history only: a client does not sync these,
-- so no revision or tombstone.
CREATE TABLE note_versions (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    note_id uuid NOT NULL,
    body text NOT NULL CHECK (char_length(body) <= 100000),
    -- When this text was saved (the note's updated_at then); created_at is
    -- when it was kept, which decides when the next one is due.
    saved_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    -- A version is always of a note of the same user; gone with it.
    FOREIGN KEY (owner_id, note_id) REFERENCES notes (owner_id, id)
        ON DELETE CASCADE
);

-- A note's versions, newest first.
CREATE INDEX note_versions_note_idx ON note_versions (note_id, created_at DESC);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON note_versions
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
