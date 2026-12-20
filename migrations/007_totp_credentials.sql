-- TOTP (authenticator app) as a second factor (docs/adr/0003, decision 8).
--
-- The secret is encrypted by the app (AES-256-GCM, key CLOUD_MFA_KEY, user
-- id as associated data): a leaked dump or backup gives no usable secrets.
-- confirmed_at stays NULL until the user has entered one correct code;
-- until then the factor is not active. last_used_step is the time step of
-- the latest accepted code, so no code can be used twice.

CREATE TABLE totp_credentials (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL UNIQUE REFERENCES users (id) ON DELETE CASCADE,
    -- nonce (12) + ciphertext (32) + tag (16); a little room, never huge.
    secret_ciphertext bytea NOT NULL
        CHECK (length(secret_ciphertext) BETWEEN 29 AND 200),
    confirmed_at timestamptz,
    last_used_step bigint,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON totp_credentials
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
