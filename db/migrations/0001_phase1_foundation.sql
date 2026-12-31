-- Phase 1 foundation schema (draft). Only constraints confirmed by the user are enforced;
-- everything else stays unconstrained text/nullable and is marked TODO(confirm).
-- See docs/phase-1-logical-model-draft.md.

BEGIN;

-- ---------- identity and access ----------
CREATE TABLE app_user (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    login_name    text NOT NULL UNIQUE,
    display_name  text,
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE team (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name       text NOT NULL UNIQUE,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE team_membership (
    team_id    bigint NOT NULL REFERENCES team(id),
    user_id    bigint NOT NULL REFERENCES app_user(id),
    role       text,  -- TODO(confirm): role set
    valid_from timestamptz NOT NULL DEFAULT now(),
    valid_to   timestamptz,
    PRIMARY KEY (team_id, user_id, valid_from)
);

CREATE TABLE data_source (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code        text NOT NULL UNIQUE,   -- e.g. customer_apex, internal_apex, standards_list, cert_folder
    kind        text NOT NULL,          -- website / excel / folder / api
    description text,
    enabled     boolean NOT NULL DEFAULT true
    -- credentials are never stored here (environment / ignored .env only)
);

-- Team membership never implies source access; grants are explicit.
CREATE TABLE source_access_grant (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    data_source_id bigint NOT NULL REFERENCES data_source(id),
    user_id        bigint REFERENCES app_user(id),
    team_id        bigint REFERENCES team(id),
    granted_at     timestamptz NOT NULL DEFAULT now(),
    revoked_at     timestamptz,
    CHECK ((user_id IS NULL) <> (team_id IS NULL))
);

-- ---------- ingestion and traceability ----------
CREATE TABLE ingestion_run (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    data_source_id bigint NOT NULL REFERENCES data_source(id),
    run_by_user_id bigint REFERENCES app_user(id),  -- NULL = service identity
    parameters     jsonb NOT NULL DEFAULT '{}',     -- e.g. location=SHA, report template
    started_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    status         text NOT NULL                    -- TODO(confirm): status set
);

CREATE TABLE ingestion_error (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ingestion_run_id bigint NOT NULL REFERENCES ingestion_run(id),
    error_type       text NOT NULL,
    message          text,
    location         text,
    occurred_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE raw_source_record (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    data_source_id   bigint NOT NULL REFERENCES data_source(id),
    source_locator   text NOT NULL,   -- TODO(confirm): locator composition per source
    first_observed_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (data_source_id, source_locator)
);

-- Append-only: re-collecting identical content adds no row; changed content adds a version.
CREATE TABLE source_record_version (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    raw_source_record_id bigint NOT NULL REFERENCES raw_source_record(id),
    ingestion_run_id     bigint NOT NULL REFERENCES ingestion_run(id),
    content              jsonb,           -- raw row/fields, or NULL when stored by reference
    content_ref          text,
    content_sha256       text NOT NULL,
    observed_at          timestamptz NOT NULL,
    UNIQUE (raw_source_record_id, content_sha256)
);

CREATE TABLE field_mapping_version (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    data_source_id bigint NOT NULL REFERENCES data_source(id),
    version        integer NOT NULL,
    mapping        jsonb NOT NULL,
    published_at   timestamptz NOT NULL DEFAULT now(),
    UNIQUE (data_source_id, version)
);

-- ---------- assets and identifiers ----------
CREATE TABLE asset (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Identifiers are business keys with a namespace; deliberately NOT unique
-- (internal Instrument ID repeats 103 rows in the global export; SN reuse unconfirmed).
CREATE TABLE asset_identifier (
    id                       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    asset_id                 bigint NOT NULL REFERENCES asset(id),
    id_type                  text NOT NULL,      -- sn / device_id
    id_value                 text NOT NULL,
    namespace                text NOT NULL,      -- e.g. CN-SHA, customer
    source_record_version_id bigint REFERENCES source_record_version(id)
);
CREATE INDEX asset_identifier_lookup ON asset_identifier (id_type, id_value);

CREATE TABLE identifier_match_candidate (
    id                       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sn_identifier_id         bigint NOT NULL REFERENCES asset_identifier(id),
    device_identifier_id     bigint NOT NULL REFERENCES asset_identifier(id),
    evidence_version_id      bigint REFERENCES source_record_version(id),  -- Standards List is authoritative
    note                     text,
    UNIQUE (sn_identifier_id, device_identifier_id)
);

CREATE TABLE identifier_match_decision (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    candidate_id bigint NOT NULL REFERENCES identifier_match_candidate(id),
    decision     text NOT NULL,   -- TODO(confirm): confirmed / rejected / revoked
    decided_by   bigint NOT NULL REFERENCES app_user(id),
    decided_at   timestamptz NOT NULL DEFAULT now(),
    note         text
);

CREATE TABLE customer_board_profile (
    asset_id   bigint PRIMARY KEY REFERENCES asset(id),
    attributes jsonb NOT NULL DEFAULT '{}'   -- TODO(confirm): promote stable columns later
);

CREATE TABLE internal_device_profile (
    asset_id   bigint PRIMARY KEY REFERENCES asset(id),
    attributes jsonb NOT NULL DEFAULT '{}'
);

-- ---------- customer calibration tasks ----------
CREATE TABLE customer_cal_task (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    board_asset_id   bigint NOT NULL REFERENCES customer_board_profile(asset_id),
    created_at       timestamptz NOT NULL DEFAULT now()
);

-- Confirmed: SO# identifies a task within its source; when SO# is empty the SN is used
-- (newest Dock Date first). The fallback key is later linked to the same task when an SO# appears.
CREATE TABLE customer_task_source_link (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id         bigint NOT NULL REFERENCES customer_cal_task(id),
    data_source_id  bigint NOT NULL REFERENCES data_source(id),
    key_kind        text NOT NULL CHECK (key_kind IN ('SO', 'SN_FALLBACK')),
    source_task_key text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (data_source_id, key_kind, source_task_key)
);

-- Per-collection snapshot. DTG is days remaining at observation time (confirmed),
-- stored unrounded; due date = observed_at + dtg_days.
CREATE TABLE customer_task_observation (
    id                       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    task_id                  bigint NOT NULL REFERENCES customer_cal_task(id),
    source_record_version_id bigint NOT NULL REFERENCES source_record_version(id),
    observed_at              timestamptz NOT NULL,
    dtg_days                 numeric,
    dock_date                date,
    service_status           text,   -- raw source value, normalised in the transformation layer
    UNIQUE (task_id, source_record_version_id)
);

-- ---------- internal calibration ----------
CREATE TABLE internal_cal_record (
    id                       bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    device_asset_id          bigint NOT NULL REFERENCES internal_device_profile(asset_id),
    source_record_version_id bigint REFERENCES source_record_version(id),
    calibration_date         date,
    interval_months          integer,
    calibration_due          date
);

-- ---------- certificates ----------
CREATE TABLE cert_document (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ingestion_run_id bigint NOT NULL REFERENCES ingestion_run(id),
    file_locator     text NOT NULL,
    content_sha256   text NOT NULL,
    first_seen_at    timestamptz NOT NULL DEFAULT now(),
    UNIQUE (file_locator, content_sha256)
);

-- Standard ID_YYYYMMDD certificates use the filename date; Infineon Wuxi certificates store SN in
-- the filename and the calibration date in PDF content.
CREATE TABLE cert_parse_record (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cert_document_id bigint NOT NULL REFERENCES cert_document(id),
    parser_version   text NOT NULL,
    extracted_id     text,
    extracted_sn     text,
    calibration_date date,
    date_source      text CHECK (date_source IN ('filename', 'content')),
    error            text,
    parsed_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE cert_task_link_candidate (
    id               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cert_document_id bigint NOT NULL REFERENCES cert_document(id),
    task_id          bigint NOT NULL REFERENCES customer_cal_task(id),
    basis            text NOT NULL,
    rule_version     text,
    UNIQUE (cert_document_id, task_id)
);

CREATE TABLE cert_task_link_decision (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    candidate_id bigint NOT NULL REFERENCES cert_task_link_candidate(id),
    decision     text NOT NULL,   -- TODO(confirm): confirmed / rejected / revoked
    decided_by   bigint NOT NULL REFERENCES app_user(id),
    decided_at   timestamptz NOT NULL DEFAULT now(),
    note         text
);

-- ---------- rules and audit ----------
CREATE TABLE rule (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    scope         text NOT NULL CHECK (scope IN ('personal', 'team')),
    owner_user_id bigint REFERENCES app_user(id),
    owner_team_id bigint REFERENCES team(id),
    applies_to    text NOT NULL,   -- customer_delivery / internal_due
    CHECK ((scope = 'personal' AND owner_user_id IS NOT NULL AND owner_team_id IS NULL)
        OR (scope = 'team' AND owner_team_id IS NOT NULL AND owner_user_id IS NULL))
);

-- definition is validated against a controlled schema in the application layer.
CREATE TABLE rule_version (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    rule_id      bigint NOT NULL REFERENCES rule(id),
    version      integer NOT NULL,
    definition   jsonb NOT NULL,
    status       text NOT NULL,   -- TODO(confirm): lifecycle
    published_at timestamptz,
    UNIQUE (rule_id, version)
);

CREATE TABLE rule_approval_decision (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    rule_version_id bigint NOT NULL REFERENCES rule_version(id),
    decision        text NOT NULL,
    decided_by      bigint NOT NULL REFERENCES app_user(id),
    decided_at      timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE rule_execution (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    rule_version_id bigint NOT NULL REFERENCES rule_version(id),
    run_by_user_id  bigint REFERENCES app_user(id),
    executed_at     timestamptz NOT NULL DEFAULT now(),
    input_versions  bigint[] NOT NULL DEFAULT '{}'   -- source_record_version ids
);

CREATE TABLE rule_result (
    id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    rule_execution_id bigint NOT NULL REFERENCES rule_execution(id),
    subject_type      text NOT NULL,
    subject_id        bigint NOT NULL,
    result            jsonb NOT NULL
);

CREATE TABLE audit_event (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor_user_id bigint REFERENCES app_user(id),  -- NULL = service
    action       text NOT NULL,
    object_type  text NOT NULL,
    object_id    bigint,
    object_version text,
    occurred_at  timestamptz NOT NULL DEFAULT now()
);

COMMIT;
