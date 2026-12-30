-- SPDX-FileCopyrightText: 2024 Tazlin <tazlin.on.github@gmail.com>
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

CREATE OR REPLACE PROCEDURE compile_imagegen_stats_totals()
LANGUAGE plpgsql
AS $$
DECLARE
    cutoff TIMESTAMP;
BEGIN
    cutoff := process_gen_stats('image');
    IF cutoff IS NULL THEN
        RETURN;
    END IF;

    -- Readers see the old or the new set atomically. Reuse IDs to avoid sequence exhaustion.
    DELETE FROM compiled_image_gen_stats_totals;
    INSERT INTO compiled_image_gen_stats_totals (
        id, created, minute_images, minute_pixels, hour_images, hour_pixels,
        day_images, day_pixels, month_images, month_pixels, total_images, total_pixels
    )
    SELECT
        1, cutoff,
        COALESCE(SUM(f.minute_requests), 0), COALESCE(SUM(f.minute_quantity), 0),
        COALESCE(SUM(f.hour_requests), 0), COALESCE(SUM(f.hour_quantity), 0),
        COALESCE(SUM(f.day_requests), 0), COALESCE(SUM(f.day_quantity), 0),
        COALESCE(SUM(f.month_requests), 0), COALESCE(SUM(f.month_quantity), 0),
        COALESCE(SUM(f.total_requests), 0), COALESCE(SUM(f.total_quantity), 0)
    FROM gen_stat_model_figures('image', cutoff) AS f;
END;
$$;
