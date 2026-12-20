-- Passkeys (WebAuthn) as a phishing-resistant way to log in
-- (docs/adr/0003, decision 8).
--
-- Only the public key is stored: the private key never leaves the user's
-- device. sign_count is the authenticator's counter; a counter that goes
-- back points to a cloned key. No attestation is stored: we do not ask
-- which brand of device someone has.

CREATE TABLE passkeys (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    credential_id bytea NOT NULL UNIQUE
        CHECK (length(credential_id) BETWEEN 1 AND 1023),
    public_key bytea NOT NULL CHECK (length(public_key) <= 2048),
    sign_count bigint NOT NULL CHECK (sign_count >= 0),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 50),
    last_used_at timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE INDEX passkeys_user_idx ON passkeys (user_id);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON passkeys
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

-- The random challenge of a passkey being added, one per user at a time.
CREATE TABLE passkey_registration_challenges (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL UNIQUE REFERENCES users (id) ON DELETE CASCADE,
    challenge bytea NOT NULL CHECK (length(challenge) = 32),
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON passkey_registration_challenges
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
