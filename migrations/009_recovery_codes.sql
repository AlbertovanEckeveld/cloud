-- One-time recovery codes, for when the authenticator app is lost
-- (docs/adr/0003, decision 8).
--
-- Only a SHA-256 of each code is stored: the codes carry 80 random bits,
-- so the hash cannot be brute-forced back. A used code keeps its row with
-- used_at set, so the user can see how many are left.

CREATE TABLE recovery_codes (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    code_hash bytea NOT NULL CHECK (length(code_hash) = 32),
    used_at timestamptz,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    UNIQUE (user_id, code_hash)
);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON recovery_codes
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
