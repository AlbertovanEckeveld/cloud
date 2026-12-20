-- The step between password and second factor (docs/adr/0003, decision 8).
--
-- After a correct password, a user with MFA gets a challenge instead of a
-- session: a random token in the __Host-mfa cookie, of which only the
-- SHA-256 hash is stored. Only once the code is right does a session
-- exist, so "a session" always means "fully logged in".

CREATE TABLE login_challenges (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    token_hash bytea NOT NULL UNIQUE CHECK (length(token_hash) = 32),
    expires_at timestamptz NOT NULL,
    used_at timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE INDEX login_challenges_expires_idx ON login_challenges (expires_at);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON login_challenges
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
