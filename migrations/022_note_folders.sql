-- Folders for notes (ADR-0006): one tree per user, synced like the notes.
CREATE TABLE note_folders (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    parent_id uuid,  -- none: at the top
    -- Upper bound only; service.py checks the characters.
    name text NOT NULL CHECK (char_length(name) <= 100),
    revision bigint NOT NULL,
    deleted_at timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    -- The target of the composite keys below.
    UNIQUE (owner_id, id),
    -- A parent is always a folder of the same user.
    FOREIGN KEY (owner_id, parent_id) REFERENCES note_folders (owner_id, id),
    CHECK (parent_id IS DISTINCT FROM id),
    -- A live folder has a name; a tombstone keeps nothing of it.
    CHECK (deleted_at IS NOT NULL OR char_length(btrim(name)) >= 1)
);

-- One name once per folder, whatever the case.
CREATE UNIQUE INDEX note_folders_name_idx
    ON note_folders (owner_id, parent_id, lower(name)) NULLS NOT DISTINCT
    WHERE deleted_at IS NULL;

CREATE TRIGGER sync BEFORE INSERT OR UPDATE ON note_folders
    FOR EACH ROW EXECUTE FUNCTION set_sync_columns();

-- Notes go in a folder (none: at the top) and get a title [[links]] can
-- find: required and unique per folder.
ALTER TABLE notes ADD COLUMN folder_id uuid;
ALTER TABLE notes ADD FOREIGN KEY (owner_id, folder_id)
    REFERENCES note_folders (owner_id, id);

-- Existing notes: every live one gets a usable title first.
UPDATE notes SET title = 'Naamloos ' || left(id::text, 8)
    WHERE deleted_at IS NULL AND btrim(title) = '';
UPDATE notes SET title = regexp_replace(title, '[][#^|\\/]', '-', 'g')
    WHERE deleted_at IS NULL AND title ~ '[][#^|\\/]';
UPDATE notes AS n SET title = left(n.title, 190) || ' (' || d.nr || ')'
    FROM (
        SELECT id, row_number() OVER (
            PARTITION BY owner_id, lower(title) ORDER BY created_at, id
        ) AS nr
        FROM notes WHERE deleted_at IS NULL
    ) AS d
    WHERE n.id = d.id AND d.nr > 1;

ALTER TABLE notes ADD CHECK (deleted_at IS NOT NULL OR char_length(btrim(title)) >= 1);

CREATE UNIQUE INDEX notes_title_idx
    ON notes (owner_id, folder_id, lower(title)) NULLS NOT DISTINCT
    WHERE deleted_at IS NULL;
