-- Second bed and its node: zone bed-2 and device pi-02 (one node per zone). See "Adding a node"
-- in infra/README.md. Deploy it before pi-02 sends its first reading: a reading for a zone that
-- is not in `zones` goes to the DLQ (unknown_zone).
--
-- pi-02 is registered here, or moved here if it already exists (e.g. registered without a zone
-- by an early event, or in another zone by a test run): the ingestion service only sets the zone
-- of a device that has none, so it would never move it by itself. Its old readings keep their
-- own zone_id.

-- migrate:up
INSERT INTO zones (id, name) VALUES ('bed-2', 'Bed 2') ON CONFLICT DO NOTHING;
INSERT INTO devices (id, zone_id) VALUES ('pi-02', 'bed-2')
ON CONFLICT (id) DO UPDATE SET zone_id = EXCLUDED.zone_id;

-- migrate:down
-- Never deletes data: once pi-02 or bed-2 have readings, events, decisions or forecasts, the
-- rollback leaves the device and the zone in place (delete or move that data by hand first).
DELETE FROM devices WHERE id = 'pi-02' AND zone_id = 'bed-2'
  AND NOT EXISTS (SELECT FROM readings WHERE device_id = 'pi-02')
  AND NOT EXISTS (SELECT FROM irrigation_events WHERE device_id = 'pi-02');
DELETE FROM zones WHERE id = 'bed-2'
  AND NOT EXISTS (SELECT FROM devices WHERE zone_id = 'bed-2')
  AND NOT EXISTS (SELECT FROM readings WHERE zone_id = 'bed-2')
  AND NOT EXISTS (SELECT FROM decisions WHERE zone_id = 'bed-2')
  AND NOT EXISTS (SELECT FROM forecasts WHERE zone_id = 'bed-2');
