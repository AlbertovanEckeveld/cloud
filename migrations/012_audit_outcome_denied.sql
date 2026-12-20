-- A third audit outcome: "denied" (docs/adr/0003).
--
-- "failure" is a wrong password or code; "denied" is an authenticated user
-- asking for something their rights do not allow. Kept apart, so attempts
-- to go beyond one's rights can be found without the noise of typos.
-- Recorded in its own transaction, because the refused action rolls back.

ALTER TABLE audit_events DROP CONSTRAINT audit_events_outcome_check;
ALTER TABLE audit_events ADD CONSTRAINT audit_events_outcome_check
    CHECK (outcome IN ('success', 'failure', 'denied'));
