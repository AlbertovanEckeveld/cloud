-- Groups inside one organization (docs/adr/0003): its owners and admins
-- put members in them; apps can require one and receive their names.
CREATE TABLE groups (
    id uuid PRIMARY KEY,
    organization_id uuid NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    -- Goes into tokens, and apps such as Proxmox use it as a group name.
    name text NOT NULL CHECK (name ~ '^[a-z0-9][a-z0-9-]{1,39}$'),
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    UNIQUE (organization_id, name),
    -- The target of the composite key below.
    UNIQUE (organization_id, id)
);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON groups
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();

-- Both keys carry the organization: a group and its members can only ever be
-- of the same one, and leaving the organization leaves its groups too.
CREATE TABLE group_memberships (
    id uuid PRIMARY KEY,
    organization_id uuid NOT NULL,
    group_id uuid NOT NULL,
    user_id uuid NOT NULL,
    created_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    UNIQUE (group_id, user_id),
    FOREIGN KEY (organization_id, group_id)
        REFERENCES groups (organization_id, id) ON DELETE CASCADE,
    FOREIGN KEY (organization_id, user_id)
        REFERENCES organization_memberships (organization_id, user_id)
        ON DELETE CASCADE
);

CREATE INDEX group_memberships_member_idx
    ON group_memberships (organization_id, user_id);

CREATE TRIGGER timestamps BEFORE INSERT OR UPDATE ON group_memberships
    FOR EACH ROW EXECUTE FUNCTION set_timestamps();
