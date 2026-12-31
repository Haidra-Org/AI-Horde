-- SPDX-FileCopyrightText: 2026 Tazlin
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- All objects here are managed by PostgreSQL, including on fresh installs.
DROP PROCEDURE IF EXISTS trim_raw_gen_stats(interval);
DROP PROCEDURE IF EXISTS record_gen_stat_archive(text, timestamp, bigint);
DROP PROCEDURE IF EXISTS seal_gen_stat_history(text, integer);
DROP PROCEDURE IF EXISTS seal_gen_stat_buckets(text, integer);
DROP PROCEDURE IF EXISTS reconcile_gen_stat_buckets(text, timestamp, timestamp);
DROP FUNCTION IF EXISTS gen_stat_seal_is_current(text, timestamp);

CREATE TABLE IF NOT EXISTS gen_stat_buckets (
    dataset text NOT NULL, bucket_start timestamp NOT NULL, model varchar(255) NOT NULL,
    requests bigint NOT NULL, quantity bigint NOT NULL,
    PRIMARY KEY (dataset, bucket_start, model)
);
CREATE TABLE IF NOT EXISTS gen_stat_model_totals (
    dataset text NOT NULL, model varchar(255) NOT NULL,
    requests bigint NOT NULL, quantity bigint NOT NULL,
    PRIMARY KEY (dataset, model)
);
-- last_source_id is the highest raw id in the counters. Snapshots publish it for the previous compiler.
CREATE TABLE IF NOT EXISTS gen_stat_progress (
    dataset text PRIMARY KEY, ready boolean NOT NULL, compacted_before timestamp
);
-- Initialize existing 65d73398 installations once. Never reset a cursor on startup after archival.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid = 'gen_stat_progress'::regclass
                   AND attname = 'last_source_id' AND NOT attisdropped) THEN
        ALTER TABLE gen_stat_progress ADD COLUMN last_source_id bigint;
        UPDATE gen_stat_progress SET last_source_id = COALESCE(
            CASE dataset WHEN 'text' THEN (SELECT max(id) FROM text_gen_stats)
                         WHEN 'image' THEN (SELECT max(id) FROM image_gen_stats) END, 0
        );
        ALTER TABLE gen_stat_progress ALTER COLUMN last_source_id SET DEFAULT 0,
                                      ALTER COLUMN last_source_id SET NOT NULL;
    END IF;
END;
$$;

-- Thin projection for the two partial hours of each window. An insert is pending until its
-- contribution to the hourly and lifetime counters commits in the same transaction.
CREATE TABLE IF NOT EXISTS gen_stat_events (
    dataset text NOT NULL, source_id bigint NOT NULL, finished timestamp, model varchar(255) NOT NULL,
    quantity bigint NOT NULL, pending boolean NOT NULL,
    PRIMARY KEY (dataset, source_id)
);
CREATE INDEX IF NOT EXISTS gen_stat_pending ON gen_stat_events(dataset, source_id) WHERE pending;
CREATE INDEX IF NOT EXISTS gen_stat_edges ON gen_stat_events(dataset, finished);

-- Keep the raw generation (including image children) if projection fails. Rotation
-- must leave its source online until a subsequent refresh can replay it.
CREATE TABLE IF NOT EXISTS gen_stat_capture_failures (
    dataset text NOT NULL, source_id bigint NOT NULL, error_code text NOT NULL,
    failed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (dataset, source_id)
);

CREATE OR REPLACE FUNCTION capture_gen_stat() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    amount bigint;
    failure text;
BEGIN
    IF TG_ARGV[0] = 'image' THEN
        -- Keep writes outside the exception block. A writing subtransaction would
        -- consume another transaction ID for every successful generation.
        BEGIN
            amount := NEW.width::bigint * NEW.height * NEW.steps;
        EXCEPTION WHEN numeric_value_out_of_range THEN
            failure := SQLSTATE;
        END;
    ELSE
        amount := NEW.max_length;
    END IF;

    IF failure IS NULL THEN
        INSERT INTO gen_stat_events VALUES (TG_ARGV[0], NEW.id, NEW.finished, NEW.model, amount, true)
        ON CONFLICT (dataset, source_id) DO NOTHING;
        IF FOUND THEN
            RETURN NEW;
        END IF;
        -- Preserve the existing projection until the conflict has been investigated.
        failure := '23505';
    END IF;
    INSERT INTO gen_stat_capture_failures(dataset, source_id, error_code) VALUES (TG_ARGV[0], NEW.id, failure);
    RAISE WARNING 'Generation statistic capture deferred for % id % (SQLSTATE %)', TG_ARGV[0], NEW.id, failure;
    RETURN NEW;
END;
$$;

-- The new compiler replaces its entire snapshot before inserting. The old one
-- appends to it and could skip late commits below the published cursor. Only
-- prepare-downgrade converts a verified snapshot to legacy sequence IDs.
CREATE OR REPLACE FUNCTION guard_gen_stat_handoff() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    needs_handoff boolean;
BEGIN
    EXECUTE format('SELECT EXISTS (SELECT FROM %I.%I WHERE id < 0)', TG_TABLE_SCHEMA, TG_TABLE_NAME)
        INTO needs_handoff;
    IF needs_handoff THEN
        RAISE EXCEPTION 'Unsafe legacy statistics handoff for %. Restore the new compilers and run prepare-downgrade.', TG_TABLE_NAME;
    END IF;
    RETURN NULL;
END;
$$;

-- Install once. The table locks fence pre-trigger transactions, including late commits.
DO $$
DECLARE
    ds text;
    snapshot text;
BEGIN
    FOREACH ds IN ARRAY ARRAY['text', 'image'] LOOP
        IF NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid = (ds || '_gen_stats')::regclass AND tgname = 'capture_gen_stat') THEN
            EXECUTE format('CREATE TRIGGER capture_gen_stat AFTER INSERT ON %I FOR EACH ROW EXECUTE FUNCTION capture_gen_stat(%L)',
                           ds || '_gen_stats', ds);
            EXECUTE format('INSERT INTO gen_stat_progress(dataset, ready) VALUES (%L, NOT EXISTS (SELECT FROM %I))
                            ON CONFLICT (dataset) DO NOTHING', ds, ds || '_gen_stats');
        END IF;
        FOREACH snapshot IN ARRAY ARRAY['compiled_' || ds || '_gen_stats_totals', 'compiled_' || ds || '_gen_stats_models'] LOOP
            IF NOT EXISTS (SELECT FROM pg_trigger WHERE tgrelid = snapshot::regclass AND tgname = 'guard_gen_stat_handoff') THEN
                EXECUTE format('CREATE TRIGGER guard_gen_stat_handoff BEFORE INSERT ON %I
                                FOR EACH STATEMENT EXECUTE FUNCTION guard_gen_stat_handoff()', snapshot);
            END IF;
        END LOOP;
    END LOOP;
END;
$$;

CREATE OR REPLACE VIEW gen_stat_rows AS
SELECT 'text'::text AS dataset, finished, model, max_length::bigint AS quantity, id AS source_id FROM text_gen_stats
UNION ALL
SELECT 'image', finished, model, width::bigint * height * steps, id FROM image_gen_stats;

-- Taking the failure rows and rebuilding events is atomic. Never discard a duplicate
-- or a missing source: the failed replay rolls back and leaves the diagnostic intact.
CREATE OR REPLACE PROCEDURE retry_gen_stat_capture(ds text) LANGUAGE plpgsql AS $$
DECLARE
    failures bigint;
    recovered bigint;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('gen_stats:' || ds));
    IF NOT EXISTS (SELECT FROM gen_stat_capture_failures WHERE dataset = ds) THEN
        RETURN;
    END IF;
    WITH failed AS (
        DELETE FROM gen_stat_capture_failures WHERE dataset = ds RETURNING source_id
    ), replayed AS (
        INSERT INTO gen_stat_events
        SELECT ds, r.source_id, r.finished, r.model, r.quantity, true
        FROM failed f JOIN gen_stat_rows r ON r.source_id = f.source_id AND r.dataset = ds
        RETURNING 1
    )
    SELECT (SELECT count(*) FROM failed), (SELECT count(*) FROM replayed) INTO failures, recovered;
    IF failures <> recovered THEN
        RAISE EXCEPTION 'Cannot recover missing raw % statistics', ds;
    END IF;
END;
$$;

-- One snapshot separates pre-trigger rows from the exact set captured by the trigger.
-- Existing cron jobs can continue publishing from raw data throughout this operation.
CREATE OR REPLACE PROCEDURE bootstrap_gen_stats(ds text) LANGUAGE plpgsql AS $$
DECLARE
    oldest timestamp := date_trunc('day', clock_timestamp() AT TIME ZONE 'utc' - interval '30 days');
BEGIN
    IF current_setting('transaction_isolation') <> 'repeatable read' THEN
        RAISE EXCEPTION 'Run bootstrap in REPEATABLE READ';
    END IF;
    CALL retry_gen_stat_capture(ds);
    IF (SELECT ready FROM gen_stat_progress WHERE dataset = ds FOR UPDATE) IS DISTINCT FROM false THEN
        RETURN;
    END IF;
    IF EXISTS (SELECT FROM gen_stat_model_totals WHERE dataset = ds)
       OR EXISTS (SELECT FROM gen_stat_buckets WHERE dataset = ds) THEN
        RAISE EXCEPTION 'Existing aggregate data for %, refusing to overlay it', ds;
    END IF;

    INSERT INTO gen_stat_buckets
    SELECT ds, CASE WHEN finished < oldest THEN date_trunc('day', finished) ELSE date_trunc('hour', finished) END,
           model, count(*), sum(quantity)
    FROM gen_stat_rows r
    WHERE r.dataset = ds AND finished IS NOT NULL
      AND NOT EXISTS (SELECT FROM gen_stat_events e WHERE e.dataset = ds AND e.pending AND e.source_id = r.source_id)
    GROUP BY 2, model;

    INSERT INTO gen_stat_model_totals
    SELECT ds, model, sum(requests), sum(quantity)
    FROM (
        SELECT model, requests, quantity FROM gen_stat_buckets WHERE dataset = ds
        UNION ALL
        SELECT model, 1, quantity FROM gen_stat_rows r
        WHERE r.dataset = ds AND finished IS NULL
          AND NOT EXISTS (SELECT FROM gen_stat_events e WHERE e.dataset = ds AND e.pending AND e.source_id = r.source_id)
    ) history GROUP BY model;

    INSERT INTO gen_stat_events
    SELECT ds, source_id, finished, model, quantity, false FROM gen_stat_rows r
    WHERE r.dataset = ds AND finished >= oldest
      AND NOT EXISTS (SELECT FROM gen_stat_events e WHERE e.dataset = ds AND e.pending AND e.source_id = r.source_id);

    -- Rows captured during the bootstrap can have lower ids. Every refresh counts them before it publishes this value.
    UPDATE gen_stat_progress SET ready = true, compacted_before = oldest,
        last_source_id = COALESCE((SELECT max(source_id) FROM gen_stat_rows WHERE dataset = ds), 0)
    WHERE dataset = ds;
END;
$$;

CREATE OR REPLACE FUNCTION process_gen_stats(ds text) RETURNS timestamp LANGUAGE plpgsql AS $$
DECLARE
    cutoff timestamp;
    oldest timestamp;
    previous_day timestamp;
BEGIN
    CALL retry_gen_stat_capture(ds);
    SELECT compacted_before INTO previous_day FROM gen_stat_progress WHERE dataset = ds AND ready;
    IF NOT FOUND THEN
        RAISE WARNING 'Run bootstrap_gen_stats for % before publishing', ds;
        RETURN NULL;
    END IF;
    cutoff := clock_timestamp() AT TIME ZONE 'utc';
    oldest := date_trunc('day', cutoff - interval '30 days');
    IF previous_day > oldest THEN
        RAISE EXCEPTION 'Clock moved behind retained generation data';
    END IF;

    -- Merge expired non-midnight hours into their day's midnight row. NULL times count only for lifetime.
    IF previous_day IS NULL OR previous_day < oldest THEN
        WITH expired AS (
            DELETE FROM gen_stat_buckets
            WHERE dataset = ds AND bucket_start >= COALESCE(previous_day, '-infinity') AND bucket_start < oldest
              AND bucket_start <> date_trunc('day', bucket_start)
            RETURNING *
        )
        INSERT INTO gen_stat_buckets AS b
        SELECT ds, date_trunc('day', bucket_start), model, sum(requests), sum(quantity) FROM expired GROUP BY 2, model
        ON CONFLICT (dataset, bucket_start, model) DO UPDATE
        SET requests = b.requests + EXCLUDED.requests, quantity = b.quantity + EXCLUDED.quantity;
        UPDATE gen_stat_progress SET compacted_before = oldest WHERE dataset = ds;
    END IF;

    WITH batch AS (
        UPDATE gen_stat_events SET pending = false WHERE dataset = ds AND pending RETURNING *
    ), buckets AS (
        INSERT INTO gen_stat_buckets AS b
        SELECT ds, CASE WHEN finished < oldest THEN date_trunc('day', finished) ELSE date_trunc('hour', finished) END,
               model, count(*), sum(quantity) FROM batch WHERE finished IS NOT NULL GROUP BY 2, model
        ON CONFLICT (dataset, bucket_start, model) DO UPDATE
        SET requests = b.requests + EXCLUDED.requests, quantity = b.quantity + EXCLUDED.quantity
    ), progress AS (
        UPDATE gen_stat_progress SET last_source_id = GREATEST(last_source_id, (SELECT max(source_id) FROM batch))
        WHERE dataset = ds AND EXISTS (SELECT FROM batch)
    )
    INSERT INTO gen_stat_model_totals AS t
    SELECT ds, model, count(*), sum(quantity) FROM batch GROUP BY model
    ON CONFLICT (dataset, model) DO UPDATE
    SET requests = t.requests + EXCLUDED.requests, quantity = t.quantity + EXCLUDED.quantity;

    DELETE FROM gen_stat_events WHERE dataset = ds AND NOT pending AND (finished < oldest OR finished IS NULL);
    RETURN cutoff;
END;
$$;

CREATE OR REPLACE FUNCTION gen_stat_model_figures(p_dataset TEXT, p_cutoff TIMESTAMP)
RETURNS TABLE (
    model VARCHAR(255),
    minute_requests BIGINT,
    minute_quantity BIGINT,
    hour_requests BIGINT,
    hour_quantity BIGINT,
    day_requests BIGINT,
    day_quantity BIGINT,
    month_requests BIGINT,
    month_quantity BIGINT,
    total_requests BIGINT,
    total_quantity BIGINT
)
LANGUAGE sql STABLE AS $$
    WITH spans AS (
        SELECT period, p_cutoff - span AS start_at, date_trunc('hour', p_cutoff) AS end_hour
        FROM (VALUES ('minute', interval '1 minute'), ('hour', interval '1 hour'),
                     ('day', interval '1 day'), ('month', interval '30 days')) v(period, span)
    ), windows AS (
        SELECT *, date_trunc('hour', start_at) + interval '1 hour' AS next_hour FROM spans
    ), edges AS (
        SELECT period, start_at AS lo, least(next_hour, p_cutoff) AS hi FROM windows
        UNION ALL
        SELECT period, end_hour, p_cutoff FROM windows WHERE next_hour <= end_hour
    ), figures AS (
        SELECT period, e.model, count(*) AS n, sum(e.quantity) AS q FROM edges
        JOIN gen_stat_events e ON e.dataset = p_dataset AND NOT e.pending AND e.finished >= lo AND e.finished < hi
        GROUP BY period, e.model
        UNION ALL
        SELECT period, b.model, sum(b.requests), sum(b.quantity) FROM windows
        JOIN gen_stat_buckets b ON b.dataset = p_dataset AND b.bucket_start >= next_hour AND b.bucket_start < end_hour
        GROUP BY period, b.model
        UNION ALL
        SELECT 'total', t.model, t.requests, t.quantity FROM gen_stat_model_totals t WHERE t.dataset = p_dataset
    )
    SELECT f.model,
           COALESCE(sum(n) FILTER (WHERE period = 'minute'), 0)::bigint, COALESCE(sum(q) FILTER (WHERE period = 'minute'), 0)::bigint,
           COALESCE(sum(n) FILTER (WHERE period = 'hour'), 0)::bigint, COALESCE(sum(q) FILTER (WHERE period = 'hour'), 0)::bigint,
           COALESCE(sum(n) FILTER (WHERE period = 'day'), 0)::bigint, COALESCE(sum(q) FILTER (WHERE period = 'day'), 0)::bigint,
           COALESCE(sum(n) FILTER (WHERE period = 'month'), 0)::bigint, COALESCE(sum(q) FILTER (WHERE period = 'month'), 0)::bigint,
           COALESCE(sum(n) FILTER (WHERE period = 'total'), 0)::bigint, COALESCE(sum(q) FILTER (WHERE period = 'total'), 0)::bigint
    FROM figures f GROUP BY f.model;
$$;
