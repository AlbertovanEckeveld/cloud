-- Password credentials, separate from users (docs/adr/0003).
--
-- A user may have no password (passkey-only or federated, later), and a
-- SELECT on users can never leak a hash by accident.

CREATE TABLE password_credentials (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL UNIQUE REFERENCES users (id) ON DELETE CASCADE,
    -- Only Argon2id hashes in PHC format; never a plaintext password.
    hash text NOT NULL CHECK (hash LIKE '$argon2id$%'),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON password_credentials
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
