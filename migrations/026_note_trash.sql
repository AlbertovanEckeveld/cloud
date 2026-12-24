-- The trash (ADR-0006, N4e): a deleted note or folder keeps its content until
-- the trash is emptied. trash_batch: what went in together (a folder with
-- everything in it), so it comes back together. Synced like the rest
-- (ADR-0002): putting in and taking out are updates with a new revision.
ALTER TABLE notes
    ADD COLUMN trashed_at timestamptz,
    ADD COLUMN trash_batch uuid,
    ADD CHECK ((trashed_at IS NULL) = (trash_batch IS NULL));

ALTER TABLE note_folders
    ADD COLUMN trashed_at timestamptz,
    ADD COLUMN trash_batch uuid,
    ADD CHECK ((trashed_at IS NULL) = (trash_batch IS NULL));

-- A title or name is unique among what is not in the trash: one in the trash
-- does not keep it taken.
DROP INDEX notes_title_idx;
CREATE UNIQUE INDEX notes_title_idx
    ON notes (owner_id, folder_id, lower(title)) NULLS NOT DISTINCT
    WHERE deleted_at IS NULL AND trashed_at IS NULL;

DROP INDEX note_folders_name_idx;
CREATE UNIQUE INDEX note_folders_name_idx
    ON note_folders (owner_id, parent_id, lower(name)) NULLS NOT DISTINCT
    WHERE deleted_at IS NULL AND trashed_at IS NULL;

-- One batch, to put back.
CREATE INDEX notes_trash_idx ON notes (owner_id, trash_batch)
    WHERE trashed_at IS NOT NULL;
CREATE INDEX note_folders_trash_idx ON note_folders (owner_id, trash_batch)
    WHERE trashed_at IS NOT NULL;
