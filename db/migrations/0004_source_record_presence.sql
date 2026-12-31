-- Which source records a run actually saw (even when their content was unchanged).
-- Used to show only the source's current contents, e.g. rows deleted from an Excel sheet drop out.
BEGIN;

CREATE TABLE source_record_presence (
    ingestion_run_id  bigint NOT NULL REFERENCES ingestion_run(id),
    raw_source_record_id bigint NOT NULL REFERENCES raw_source_record(id),
    PRIMARY KEY (ingestion_run_id, raw_source_record_id)
);

COMMIT;
