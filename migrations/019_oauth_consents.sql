-- Remembered consent (docs/adr/0003): once a user allowed a third-party app
-- a scope, /authorize asks again only for more, or after a year.
CREATE TABLE oauth_consents (
    id uuid PRIMARY KEY,
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    client_id uuid NOT NULL REFERENCES oauth_clients (id) ON DELETE CASCADE,
    -- Exactly what the consent page showed; never widened afterwards.
    scope text NOT NULL CHECK (length(scope) <= 1000),
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    UNIQUE (user_id, client_id)
);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON oauth_consents
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

CREATE INDEX oauth_consents_client_idx ON oauth_consents (client_id);
CREATE INDEX oauth_consents_expires_idx ON oauth_consents (expires_at);
