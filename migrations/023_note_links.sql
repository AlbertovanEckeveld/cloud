-- [[Links]] between notes (ADR-0006): what each note links to, as written
-- (normalized), so "linked from" needs no scan of every text. Not synced:
-- a client reads the same links from the text itself.

-- The target of the composite key below: a link is always to and from one
-- user's own notes.
ALTER TABLE notes ADD UNIQUE (owner_id, id);

CREATE TABLE note_links (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    source_id uuid NOT NULL,
    -- In lower case, trimmed, without #heading: "plan" or "werk/plan".
    target text NOT NULL CHECK (char_length(target) BETWEEN 1 AND 400),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    FOREIGN KEY (owner_id, source_id) REFERENCES notes (owner_id, id)
        ON DELETE CASCADE,
    UNIQUE (source_id, target)
);

-- "Linked from": one user's links to a title or path.
CREATE INDEX note_links_target_idx ON note_links (owner_id, target);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON note_links
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

-- The links in the notes there already. Close to links.normalize, but not
-- the same: this also counts a [[link]] in code. The next save of such a
-- note stores its links exactly.
INSERT INTO note_links (id, owner_id, source_id, target, created_at, updated_at)
SELECT gen_random_uuid(), owner_id, id, target, now(), now()
FROM (
    SELECT DISTINCT n.owner_id, n.id, lower(array_to_string(ARRAY(
        SELECT btrim(part) FROM unnest(string_to_array(
            regexp_replace(m[1], '[#^].*$', ''), '/')) AS part
    ), '/')) AS target
    FROM notes AS n,
        regexp_matches(n.body, '\[\[([^][|\n]+)(\|[^][\n]*)?\]\]', 'g')
        AS m
    WHERE n.deleted_at IS NULL
) AS found
WHERE target ~ '^[^/]+(/[^/]+)*$'
    AND target !~ '[\\\x01-\x1f\x7f-\x9f]'
    AND char_length(target) <= 400;
