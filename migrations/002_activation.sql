-- Bonus: one active version per dataset. Readers that do not name a version see it, and the live_<id> view is the
-- stable place for any other reader (a dashboard, say). Switching replaces the view inside one transaction.
CREATE TABLE active_versions (
    id                  bigserial   PRIMARY KEY,
    tenant_id           text        NOT NULL,
    dataset             text        NOT NULL,
    version_id          bigint      NOT NULL REFERENCES dataset_versions (id),
    previous_version_id bigint      REFERENCES dataset_versions (id),
    activated_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, dataset)
);
