-- Snapshot of the China Matrix 'Cal Matrix' sheet per collection run.
-- Confirmed by user: Down ratio = 100 means the matrix is down.
BEGIN;

CREATE TABLE matrix_status (
    id               bigserial PRIMARY KEY,
    ingestion_run_id bigint NOT NULL REFERENCES ingestion_run(id),
    row_number       integer NOT NULL,
    booking_class    text NOT NULL,
    pn               text,
    down_ratio       numeric,
    is_down          boolean NOT NULL,
    downtime_start   date,
    downtime_end     date,
    reason           text,
    note             text,
    standards_info   text,
    UNIQUE (ingestion_run_id, row_number)
);

COMMIT;
