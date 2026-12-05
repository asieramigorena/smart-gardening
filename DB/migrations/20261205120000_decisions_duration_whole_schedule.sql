-- decisions.duration_s holds the valve time of the whole decision (valve_s of the decision API,
-- docs/contracts/decision_response.schema.json: 0-14400 s). A schedule has several openings of at
-- most 900 s each, so the original 1-900 limit (one command) was too small. NULL when holding.

-- migrate:up
ALTER TABLE decisions DROP CONSTRAINT decisions_duration_s_check;
ALTER TABLE decisions ADD CONSTRAINT decisions_duration_s_check CHECK (duration_s BETWEEN 1 AND 14400);

-- migrate:down
-- Fails if a stored decision is longer than 900 s: delete or fix those rows first.
ALTER TABLE decisions DROP CONSTRAINT decisions_duration_s_check;
ALTER TABLE decisions ADD CONSTRAINT decisions_duration_s_check CHECK (duration_s BETWEEN 1 AND 900);
