-- Apps bound to one organization: only its members, from a minimum role,
-- may log in to them (docs/adr/0003, G4c). NULL in both: open to every
-- account, as all clients were until now.
ALTER TABLE oauth_clients
    -- RESTRICT, not SET NULL: deleting the organization must never quietly
    -- open its apps to everyone.
    ADD COLUMN organization_id uuid REFERENCES organizations (id) ON DELETE RESTRICT,
    ADD COLUMN minimum_role text CHECK (minimum_role IN ('owner', 'admin', 'member')),
    ADD CHECK ((organization_id IS NULL) = (minimum_role IS NULL));

CREATE INDEX oauth_clients_organization_idx ON oauth_clients (organization_id);
