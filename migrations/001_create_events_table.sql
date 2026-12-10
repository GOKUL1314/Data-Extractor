-- 001_create_events_table.sql
-- Creates the single shared `events` table with 11 data columns plus `id` primary key,
-- duplicate-prevention unique index on registration_link, and query/enrichment indexes.

CREATE TABLE IF NOT EXISTS events (
    id                  SERIAL PRIMARY KEY,
    event_date          DATE         NOT NULL,
    event_time          TIME,
    event_name          TEXT         NOT NULL,
    host_name           VARCHAR(255),
    host_link           VARCHAR(255),
    registration_status VARCHAR(50),
    location            VARCHAR(100),
    region              TEXT,
    registration_link   VARCHAR(255)         NOT NULL UNIQUE,
    source_website      VARCHAR(255) ,
    event_information TEXT DEFAULT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

ALTER TABLE events
    ADD COLUMN IF NOT EXISTS region TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS uq_events_registration_link
    ON events (registration_link)
    WHERE registration_link IS NOT NULL AND registration_link <> '';

CREATE INDEX IF NOT EXISTS idx_events_source_website
    ON events (source_website);

CREATE INDEX IF NOT EXISTS idx_events_date
    ON events (event_date);

CREATE INDEX IF NOT EXISTS idx_events_region
    ON events (region);

CREATE INDEX IF NOT EXISTS idx_events_pending_enrichment
    ON events (id)
    WHERE event_information IS NULL
      AND registration_link IS NOT NULL
      AND registration_link <> '';

CREATE TABLE IF NOT EXISTS calenders (
    id            SERIAL PRIMARY KEY,
    calender_name TEXT   NOT NULL,
    calender_link TEXT   NOT NULL UNIQUE
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_calenders_calender_link
    ON calenders (calender_link)
    WHERE calender_link IS NOT NULL AND calender_link <> '';
