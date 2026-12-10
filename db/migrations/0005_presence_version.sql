-- Record which version each run saw. Versions are unique per content hash, so a record that changes A -> B -> A
-- reuses version A; "latest version by id" would wrongly keep returning B. Readers take the version the run saw.
BEGIN;

ALTER TABLE source_record_presence
    ADD COLUMN source_record_version_id bigint REFERENCES source_record_version(id);  -- NULL for runs before this migration

COMMIT;
