-- SPDX-FileCopyrightText: 2024 Tazlin <tazlin.on.github@gmail.com>
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

CREATE OR REPLACE PROCEDURE compile_textgen_stats_models()
LANGUAGE plpgsql
AS $$
DECLARE
    cutoff TIMESTAMP;
BEGIN
    cutoff := process_gen_stats('text');
    IF cutoff IS NULL THEN
        RETURN;
    END IF;

    -- Readers see the old or the new set atomically. Reuse IDs to avoid sequence exhaustion.
    DELETE FROM compiled_text_gen_stats_models;
    INSERT INTO compiled_text_gen_stats_models (
        id, created, model, day_requests, month_requests, total_requests
    )
    SELECT row_number() OVER (), cutoff, f.model, f.day_requests, f.month_requests, f.total_requests
    FROM gen_stat_model_figures('text', cutoff) AS f;
END;
$$;
