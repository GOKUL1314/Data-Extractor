-- Hold the write lock through validation and index creation in the migration transaction.
LOCK TABLE events IN SHARE ROW EXCLUSIVE MODE;

DO $$
DECLARE
    conflicts jsonb;
BEGIN
    SELECT jsonb_agg(to_jsonb(duplicates) ORDER BY event_ids[1]) INTO conflicts
    FROM (
        SELECT registration_link, COALESCE(source_website, '') AS source_website,
               array_agg(id ORDER BY id) AS event_ids
        FROM events
        WHERE registration_link IS NOT NULL
        GROUP BY registration_link, COALESCE(source_website, '')
        HAVING count(*) > 1
    ) AS duplicates;

    IF conflicts IS NOT NULL THEN
        RAISE EXCEPTION 'Existing events conflict on registration link and source URL'
            USING DETAIL = conflicts::text;
    END IF;
END;
$$;

-- Missing sources share one key. NULL registration links remain distinct.
CREATE UNIQUE INDEX uq_events_registration_link_source
    ON events (registration_link, (COALESCE(source_website, '')));

ALTER TABLE events DROP CONSTRAINT IF EXISTS events_registration_link_key;
DROP INDEX IF EXISTS uq_events_registration_link;
