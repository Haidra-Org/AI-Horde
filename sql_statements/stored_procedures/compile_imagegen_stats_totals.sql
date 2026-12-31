-- SPDX-FileCopyrightText: 2024 Tazlin <tazlin.on.github@gmail.com>
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

CREATE OR REPLACE PROCEDURE compile_imagegen_stats_totals()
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
    DELETE FROM compiled_image_gen_stats_totals;
    INSERT INTO compiled_image_gen_stats_totals (
        id, created, minute_images, minute_pixels, hour_images, hour_pixels,
        day_images, day_pixels, month_images, month_pixels, total_images, total_pixels, last_stat_id
    )
    SELECT
        -1, cutoff,
        COALESCE(SUM(f.minute_requests), 0), COALESCE(SUM(f.minute_quantity), 0),
        COALESCE(SUM(f.hour_requests), 0), COALESCE(SUM(f.hour_quantity), 0),
        COALESCE(SUM(f.day_requests), 0), COALESCE(SUM(f.day_quantity), 0),
        COALESCE(SUM(f.month_requests), 0), COALESCE(SUM(f.month_quantity), 0),
        COALESCE(SUM(f.total_requests), 0), COALESCE(SUM(f.total_quantity), 0),
        (SELECT last_source_id FROM gen_stat_progress WHERE dataset = 'image')
    FROM gen_stat_model_figures('image', cutoff) AS f;
END;
$$;
