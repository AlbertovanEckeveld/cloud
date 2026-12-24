-- #Tags in the text of a note (ADR-0006, N4c): which tags each note has,
-- so the tree can count them and a tag can list its notes without a scan of
-- every text. Derived from the text on every save, like note_links; not
-- synced: a client reads the same tags from the text itself.

CREATE TABLE note_tags (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    note_id uuid NOT NULL,
    -- In lower case, as tags.normalize gives it: "idee" or "idee/later".
    -- "#idee/later" is stored as both, so "idee" finds it too.
    tag text NOT NULL CHECK (char_length(tag) BETWEEN 1 AND 100),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    FOREIGN KEY (owner_id, note_id) REFERENCES notes (owner_id, id)
        ON DELETE CASCADE,
    UNIQUE (note_id, tag)
);

-- The tree's counts and a tag's notes: one user's rows for one tag.
CREATE INDEX note_tags_tag_idx ON note_tags (owner_id, tag);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON note_tags
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

-- The tags in the notes there already. Close to markdown.tags_of, but not
-- the same: this also counts a #tag in code or in a heading, and keeps more
-- than 100. The next save of such a note stores its tags exactly.
INSERT INTO note_tags (id, owner_id, note_id, tag, created_at, updated_at)
SELECT gen_random_uuid(), owner_id, id, tag, now(), now()
FROM (
    SELECT DISTINCT n.owner_id, n.id, lower(array_to_string(
        (string_to_array(m[2], '/'))[1:depth], '/')) AS tag
    FROM notes AS n,
        regexp_matches(n.body,
            '(^|[[:space:]([*_~"''])#([[:alnum:]_-]+(/[[:alnum:]_-]+)*)', 'g')
        AS m,
        generate_series(1, cardinality(string_to_array(m[2], '/'))) AS depth
    WHERE n.deleted_at IS NULL
) AS found
WHERE tag ~ '[[:alpha:]]' AND char_length(tag) <= 100;
