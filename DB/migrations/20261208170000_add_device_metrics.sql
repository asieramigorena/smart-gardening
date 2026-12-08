-- Health of the nodes (CPU, RAM, disk), one row per sample (docs/contracts/metrics.schema.json).
-- app and grafana get their privileges from the default ones set in the first migration.

-- migrate:up
CREATE TABLE device_metrics (
  id               bigserial PRIMARY KEY,
  device_id        text NOT NULL REFERENCES devices (id),
  ts               timestamptz NOT NULL,
  received_at      timestamptz NOT NULL,
  cpu_temp         numeric,          -- degrees Celsius
  cpu_usage        numeric,          -- %
  load_1m          numeric,
  mem_total_mb     integer,
  mem_available_mb integer,
  disk_used_pct    numeric,          -- root filesystem
  uptime_s         bigint,
  raw              jsonb NOT NULL,
  UNIQUE (device_id, ts)             -- also the index for the dashboard queries
);

-- migrate:down
DROP TABLE device_metrics;
