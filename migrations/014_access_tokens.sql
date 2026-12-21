-- Opaque access tokens (docs/adr/0003, G2b).
--
-- Stored only as their SHA-256: the token itself goes to the client once.
-- Short-lived (10 minutes); a row is what /userinfo and, later,
-- introspection and revocation look at.

CREATE TABLE access_tokens (
    id uuid PRIMARY KEY,
    token_hash bytea NOT NULL UNIQUE CHECK (length(token_hash) = 32),
    client_id uuid NOT NULL REFERENCES oauth_clients (id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    scope text NOT NULL CHECK (length(scope) <= 1000),
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE INDEX access_tokens_expires_idx ON access_tokens (expires_at);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON access_tokens
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
