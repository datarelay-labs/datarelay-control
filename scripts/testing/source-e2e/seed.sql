CREATE TABLE IF NOT EXISTS source_e2e_rows (
  id SERIAL PRIMARY KEY,
  event_id TEXT NOT NULL,
  message TEXT NOT NULL,
  severity TEXT NOT NULL,
  event_ts TIMESTAMPTZ NOT NULL,
  ordering_seq INT NOT NULL
);
DELETE FROM source_e2e_rows;
INSERT INTO source_e2e_rows (event_id, message, severity, event_ts, ordering_seq) VALUES
 ('e2e-db-1', 'first row', 'low', '2020-01-01T00:00:00Z', 1),
 ('e2e-db-2', 'second row', 'medium', '2020-01-01T00:00:01Z', 1),
 ('e2e-db-3', 'third row', 'high', '2020-01-01T00:00:02Z', 1);
