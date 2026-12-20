-- Failed logins, to slow down password guessing (rate limiting).
--
-- One row per failed attempt, kept only as long as it counts (a short
-- window): rows are purged as new failures come in. The typed username is
-- stored as a SHA-256 digest only: people sometimes type their password
-- into the username field, and that must never be readable here.

CREATE TABLE login_failures (
    id uuid PRIMARY KEY,
    username_digest bytea NOT NULL CHECK (length(username_digest) = 32),
    ip inet,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE INDEX login_failures_username_idx ON login_failures (username_digest, created_at);
CREATE INDEX login_failures_ip_idx ON login_failures (ip, created_at);
CREATE INDEX login_failures_created_idx ON login_failures (created_at);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON login_failures
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
