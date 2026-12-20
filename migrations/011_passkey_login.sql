-- Logging in with a passkey (docs/adr/0003, decision 8).
--
-- The challenge is bound to the browser that asked for it: a random token
-- in the __Host-passkey cookie, of which only the SHA-256 is stored. There
-- is no user yet: the passkey itself tells who is logging in.

CREATE TABLE passkey_login_challenges (
    id uuid PRIMARY KEY,
    token_hash bytea NOT NULL UNIQUE CHECK (length(token_hash) = 32),
    challenge bytea NOT NULL CHECK (length(challenge) = 32),
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE INDEX passkey_login_challenges_expires_idx
    ON passkey_login_challenges (expires_at);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON passkey_login_challenges
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

-- A failed passkey login has no typed username: such failures count only
-- for the address. The length check still holds whenever there is one.
ALTER TABLE login_failures ALTER COLUMN username_digest DROP NOT NULL;
