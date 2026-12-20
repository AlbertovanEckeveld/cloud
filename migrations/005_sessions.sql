-- Server-side login sessions (docs/adr/0003).
--
-- The cookie holds a random 256-bit token; only its SHA-256 hash is stored,
-- so a leaked database (or backup) gives no usable sessions.

CREATE TABLE sessions (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    token_hash bytea NOT NULL UNIQUE CHECK (length(token_hash) = 32),
    -- For the user's overview of where they are logged in; deleted with the
    -- session.
    ip inet,
    user_agent text CHECK (length(user_agent) <= 200),
    last_seen_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE INDEX sessions_user_idx ON sessions (user_id);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON sessions
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
