-- Identity core: users, organizations and memberships (docs/adr/0003).
--
-- Server-managed tables: timestamps come from set_timestamps(); they are not
-- synced to offline clients, so they have no revision or deleted_at.
-- The service layer validates the same rules; these checks are the second
-- line of defense.

CREATE TABLE users (
    id uuid PRIMARY KEY,
    -- Lowercase ASCII only: look-alike names cannot become separate accounts.
    username text NOT NULL UNIQUE
        CHECK (username ~ '^[a-z0-9][a-z0-9._-]{2,31}$'),
    display_name text NOT NULL
        CHECK (length(display_name) BETWEEN 1 AND 100),
    -- Optional: there is no mail server to verify it; OIDC clients may need it.
    email text UNIQUE
        CHECK (length(email) <= 254 AND email = lower(email)),
    status text NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'disabled')),
    is_platform_admin boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON users
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

CREATE TABLE organizations (
    id uuid PRIMARY KEY,
    slug text NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9-]{1,39}$'),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL
);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON organizations
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

CREATE TABLE organization_memberships (
    id uuid PRIMARY KEY,
    organization_id uuid NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    user_id uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('owner', 'admin', 'member')),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    UNIQUE (organization_id, user_id)
);

CREATE INDEX organization_memberships_user_idx ON organization_memberships (user_id);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON organization_memberships
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
