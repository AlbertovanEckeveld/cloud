-- Refresh tokens with rotation and reuse detection (docs/adr/0003, G3).
--
-- A family starts with one login (an authorization code with offline_access)
-- and ends after 30 days at the latest. Every use replaces the refresh token
-- by a new one in the same family; a token used a second time means it
-- leaked, and ends the whole family (RFC 9700 4.14.2). Used tokens are kept
-- until the family ends, so that a second use can be recognised.
-- Tokens are stored only as their SHA-256.

CREATE TABLE refresh_token_families (
    id uuid PRIMARY KEY,
    client_id uuid NOT NULL REFERENCES oauth_clients (id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    -- The scope granted at login; a refresh may ask for less, never more.
    scope text NOT NULL CHECK (length(scope) <= 1000),
    auth_time timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    revoked_at timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE INDEX refresh_token_families_expires_idx ON refresh_token_families (expires_at);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON refresh_token_families
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

CREATE TABLE refresh_tokens (
    id uuid PRIMARY KEY,
    token_hash bytea NOT NULL UNIQUE CHECK (length(token_hash) = 32),
    family_id uuid NOT NULL
        REFERENCES refresh_token_families (id) ON DELETE CASCADE,
    used_at timestamptz,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE INDEX refresh_tokens_family_idx ON refresh_tokens (family_id);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON refresh_tokens
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

-- Ending a family also ends the access tokens that came from it.
ALTER TABLE access_tokens
    ADD COLUMN family_id uuid
        REFERENCES refresh_token_families (id) ON DELETE CASCADE;

CREATE INDEX access_tokens_family_idx ON access_tokens (family_id);
