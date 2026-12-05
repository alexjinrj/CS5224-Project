-- Preserve source evidence and measurement-unit semantics in both logical databases.
-- No tenant policy changes: existing RLS remains in force.
ALTER TABLE observation ADD COLUMN IF NOT EXISTS raw_value text;
ALTER TABLE observation ADD COLUMN IF NOT EXISTS raw_unit text;
ALTER TABLE observation ADD COLUMN IF NOT EXISTS gross_floor_area_sqm double precision;
ALTER TABLE observation ADD COLUMN IF NOT EXISTS operational_boundary text;
ALTER TABLE observation ADD COLUMN IF NOT EXISTS measurement_boundary text;
ALTER TABLE observation ADD COLUMN IF NOT EXISTS parent_entity_id text;
ALTER TABLE observation ADD COLUMN IF NOT EXISTS boundary_note text;
ALTER TABLE observation ADD COLUMN IF NOT EXISTS source_location text;
