-- SPDX-FileCopyrightText: 2024 Tazlin <tazlin.on.github@gmail.com>
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

CREATE OR REPLACE PROCEDURE compile_imagegen_stats_models()
LANGUAGE plpgsql
SET horde.gen_stat_compiler = '2'
AS $$
DECLARE
    cutoff TIMESTAMP;
BEGIN
    cutoff := process_gen_stats('image');
    IF cutoff IS NULL THEN
        RETURN;
    END IF;

    -- Readers see the old or the new set atomically. Reused negative IDs neither exhaust the sequence nor collide with it.
    -- prepare-downgrade drains writers before the legacy compiler starts extending snapshots by ID.
    DELETE FROM compiled_image_gen_stats_models;
    INSERT INTO compiled_image_gen_stats_models (
        id, created, model_id, model_name, model_state, day_images, month_images, total_images, last_stat_id
    )
    SELECT
        -row_number() OVER (), cutoff,
        kim.id,
        f.model,
        -- A model is "known" when the model reference lists it at compile time.
        CASE
            WHEN kim.id IS NOT NULL THEN 'known'
            ELSE 'custom'
        END,
        f.day_requests,
        f.month_requests,
        f.total_requests,
        (SELECT last_source_id FROM gen_stat_progress WHERE dataset = 'image')
    FROM
        gen_stat_model_figures('image', cutoff) AS f
        LEFT JOIN (SELECT name, MIN(id) AS id FROM known_image_models GROUP BY name) AS kim ON kim.name = f.model;
END;
$$;
