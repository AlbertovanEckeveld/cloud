-- Objects in the notes bucket that may go (ADR-0006, N5c): the database says
-- which, so the app never lists the bucket (no ListBucket right needed, and
-- nothing is removed on a guess). A daily job removes them and the row.
--
-- A key comes here when:
-- - an upload starts, before the object is stored; the row of the attachment
--   takes it out again, in one transaction. A crash in between leaves it here.
-- - an attachment stops being live: a tombstone, or a row deleted for good
--   (a cascade when a user is removed). The triggers below do that, so no
--   code that deletes can forget it.
CREATE TABLE note_object_removals (
    id uuid PRIMARY KEY,  -- the object's key in the notes bucket
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

-- The job takes the oldest first.
CREATE INDEX note_object_removals_created_idx
    ON note_object_removals (created_at);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON note_object_removals
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

CREATE FUNCTION queue_note_object_removal() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- Queued already (a tombstone that is now deleted too): once is enough.
    INSERT INTO note_object_removals (id, created_at, updated_at)
    VALUES (OLD.id, now(), now())
    ON CONFLICT (id) DO NOTHING;
    RETURN NULL;
END;
$$;

CREATE TRIGGER queue_removal_tombstone AFTER UPDATE ON note_attachments
    FOR EACH ROW WHEN (OLD.deleted_at IS NULL AND NEW.deleted_at IS NOT NULL)
    EXECUTE FUNCTION queue_note_object_removal();

CREATE TRIGGER queue_removal_deleted AFTER DELETE ON note_attachments
    FOR EACH ROW EXECUTE FUNCTION queue_note_object_removal();

-- Before this migration a purged note kept its attachments live (unseen,
-- but counted in the limit): they become tombstones now, and so queued.
UPDATE note_attachments AS a SET name = '', deleted_at = now()
FROM notes AS n
WHERE n.id = a.note_id AND n.owner_id = a.owner_id
    AND n.deleted_at IS NOT NULL AND a.deleted_at IS NULL;

-- Tombstones from before: their object was removed at once, unless that
-- failed. Removing one that is gone already is no error.
INSERT INTO note_object_removals (id, created_at, updated_at)
SELECT id, now(), now() FROM note_attachments WHERE deleted_at IS NOT NULL
ON CONFLICT (id) DO NOTHING;
