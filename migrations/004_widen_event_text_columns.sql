-- 004_widen_event_text_columns.sql
-- Widens event string/URL columns to TEXT so long registration URLs and street addresses are never dropped.

ALTER TABLE events
    ALTER COLUMN host_name TYPE TEXT,
    ALTER COLUMN host_link TYPE TEXT,
    ALTER COLUMN registration_status TYPE TEXT,
    ALTER COLUMN location TYPE TEXT,
    ALTER COLUMN registration_link TYPE TEXT,
    ALTER COLUMN source_website TYPE TEXT;
