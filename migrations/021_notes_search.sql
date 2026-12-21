-- Full-text search in one's own notes (ADR-0006), with PostgreSQL's Dutch
-- stemmer: "boeken" finds "boek" (regular forms only, not "huizen"/"huis").
-- PostgreSQL keeps the column up to date itself; a match in the title weighs
-- more than one in the text.
ALTER TABLE notes ADD COLUMN search tsvector GENERATED ALWAYS AS (
    setweight(to_tsvector('dutch'::regconfig, title), 'A')
    || setweight(to_tsvector('dutch'::regconfig, body), 'B')
) STORED;

CREATE INDEX notes_search_idx ON notes USING gin (search)
    WHERE deleted_at IS NULL;
