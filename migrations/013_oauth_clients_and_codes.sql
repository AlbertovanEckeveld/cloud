-- OAuth/OIDC clients and authorization codes (docs/adr/0003, G2).
--
-- Redirect URIs are compared exactly (RFC 9700): no wildcards, no prefix
-- matching. A code is stored only as its SHA-256, lives 60 seconds, works
-- once, and is bound to its client, user, redirect URI and PKCE challenge.

CREATE TABLE oauth_clients (
    id uuid PRIMARY KEY,
    -- Public identifier; random, never derived from the name.
    client_id text NOT NULL UNIQUE CHECK (client_id ~ '^[A-Za-z0-9_-]{16,64}$'),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
    client_type text NOT NULL CHECK (client_type IN ('public', 'confidential')),
    -- Argon2 hash; only confidential clients have a secret.
    secret_hash text CHECK (length(secret_hash) <= 200),
    redirect_uris text[] NOT NULL
        CHECK (cardinality(redirect_uris) BETWEEN 1 AND 10),
    scopes text[] NOT NULL CHECK (cardinality(scopes) BETWEEN 1 AND 20),
    -- Trusted and run by the owner: no consent screen.
    first_party boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    CHECK ((client_type = 'confidential') = (secret_hash IS NOT NULL))
);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON oauth_clients
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

CREATE TABLE authorization_codes (
    id uuid PRIMARY KEY,
    code_hash bytea NOT NULL UNIQUE CHECK (length(code_hash) = 32),
    client_id uuid NOT NULL REFERENCES oauth_clients (id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    redirect_uri text NOT NULL CHECK (length(redirect_uri) <= 2000),
    scope text NOT NULL CHECK (length(scope) <= 1000),
    nonce text NOT NULL CHECK (length(nonce) BETWEEN 1 AND 255),
    -- S256 only: base64url of a SHA-256 is always 43 characters.
    code_challenge text NOT NULL CHECK (code_challenge ~ '^[A-Za-z0-9_-]{43}$'),
    auth_time timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE INDEX authorization_codes_expires_idx ON authorization_codes (expires_at);
CREATE INDEX authorization_codes_nonce_idx ON authorization_codes (client_id, nonce);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON authorization_codes
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
