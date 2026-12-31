-- SPDX-FileCopyrightText: 2026 Tazlin
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Before the first rotation. Compare every published measure at one cutoff against independent
-- counts. A single read-only snapshot excludes exactly the events the compiler has yet to apply.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
DO $$
DECLARE
    cutoff timestamp := clock_timestamp() AT TIME ZONE 'utc';
    ds text;
    mismatches bigint;
BEGIN
    IF EXISTS (SELECT FROM gen_stat_capture_failures) THEN
        RAISE EXCEPTION 'Unresolved generation statistic capture failures';
    END IF;
    IF to_regclass('gen_stat_archives') IS NOT NULL THEN
        RAISE EXCEPTION 'Raw rows span archive batches. Run this before the first rotation.';
    END IF;
    FOREACH ds IN ARRAY ARRAY['text', 'image'] LOOP
        IF NOT EXISTS (SELECT FROM gen_stat_progress WHERE dataset = ds AND ready) THEN
            RAISE EXCEPTION 'Bootstrap % first', ds;
        END IF;
        WITH direct AS (
            SELECT model,
                count(*) FILTER (WHERE finished >= cutoff - interval '1 minute' AND finished < cutoff),
                COALESCE(sum(quantity) FILTER (WHERE finished >= cutoff - interval '1 minute' AND finished < cutoff), 0),
                count(*) FILTER (WHERE finished >= cutoff - interval '1 hour' AND finished < cutoff),
                COALESCE(sum(quantity) FILTER (WHERE finished >= cutoff - interval '1 hour' AND finished < cutoff), 0),
                count(*) FILTER (WHERE finished >= cutoff - interval '1 day' AND finished < cutoff),
                COALESCE(sum(quantity) FILTER (WHERE finished >= cutoff - interval '1 day' AND finished < cutoff), 0),
                count(*) FILTER (WHERE finished >= cutoff - interval '30 days' AND finished < cutoff),
                COALESCE(sum(quantity) FILTER (WHERE finished >= cutoff - interval '30 days' AND finished < cutoff), 0),
                count(*), sum(quantity)
            FROM gen_stat_rows r
            WHERE r.dataset = ds AND NOT EXISTS (
                SELECT FROM gen_stat_events e WHERE e.dataset = ds AND e.pending AND e.source_id = r.source_id
            )
            GROUP BY model
        ), figures AS (SELECT * FROM gen_stat_model_figures(ds, cutoff))
        SELECT count(*) INTO mismatches FROM (
            (TABLE direct EXCEPT TABLE figures) UNION ALL (TABLE figures EXCEPT TABLE direct)
        ) differences;
        IF mismatches <> 0 THEN
            RAISE EXCEPTION '% differences in % statistics at %', mismatches, ds, cutoff;
        END IF;
        RAISE NOTICE 'Verified % at %', ds, cutoff;
    END LOOP;
END;
$$;
COMMIT;
