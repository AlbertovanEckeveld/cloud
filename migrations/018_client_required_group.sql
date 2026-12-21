-- An app of an organization can also require one of its groups (G4c with
-- groups). The key carries the organization: only a group of the app's own
-- organization fits. RESTRICT: deleting the group must never quietly open
-- the app to the whole organization.
ALTER TABLE oauth_clients
    ADD COLUMN required_group_id uuid,
    ADD FOREIGN KEY (organization_id, required_group_id)
        REFERENCES groups (organization_id, id) ON DELETE RESTRICT,
    -- A composite key is not checked when one column is NULL: say it here.
    ADD CHECK (required_group_id IS NULL OR organization_id IS NOT NULL);

CREATE INDEX oauth_clients_required_group_idx ON oauth_clients (required_group_id);
