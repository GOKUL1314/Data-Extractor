ALTER TABLE events
    ALTER COLUMN event_date DROP NOT NULL,
    ALTER COLUMN event_name DROP NOT NULL,
    ALTER COLUMN registration_link DROP NOT NULL;
