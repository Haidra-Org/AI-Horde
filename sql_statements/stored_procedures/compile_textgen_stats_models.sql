-- SPDX-FileCopyrightText: 2024 Tazlin <tazlin.on.github@gmail.com>
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

CREATE OR REPLACE PROCEDURE compile_textgen_stats_models()
LANGUAGE plpgsql
SET horde.gen_stat_compiler = '2'
AS $$
DECLARE
    cutoff TIMESTAMP;
BEGIN
    cutoff := process_gen_stats('text');
    IF cutoff IS NULL THEN
        RETURN;
    END IF;

    -- Readers see the old or the new set atomically. Reused negative IDs neither exhaust the sequence nor collide with it.
    -- prepare-downgrade drains writers before the legacy compiler starts extending snapshots by ID.
    DELETE FROM compiled_text_gen_stats_models;
    INSERT INTO compiled_text_gen_stats_models (
        id, created, model, day_requests, month_requests, total_requests, last_stat_id
    )
    SELECT -row_number() OVER (), cutoff, f.model, f.day_requests, f.month_requests, f.total_requests,
        (SELECT last_source_id FROM gen_stat_progress WHERE dataset = 'text')
    FROM gen_stat_model_figures('text', cutoff) AS f;
END;
$$;
