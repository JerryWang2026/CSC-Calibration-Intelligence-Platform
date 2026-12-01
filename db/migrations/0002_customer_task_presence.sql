-- Which tasks a collection run actually saw (even when their content was unchanged).
-- Tasks absent from the latest run are no longer in the source's current view.
BEGIN;

CREATE TABLE customer_task_presence (
    ingestion_run_id         bigint NOT NULL REFERENCES ingestion_run(id),
    task_id                  bigint NOT NULL REFERENCES customer_cal_task(id),
    source_record_version_id bigint NOT NULL REFERENCES source_record_version(id),
    PRIMARY KEY (ingestion_run_id, task_id)
);

COMMIT;
