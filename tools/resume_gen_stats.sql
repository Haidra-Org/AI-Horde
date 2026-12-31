-- SPDX-FileCopyrightText: 2026 Tazlin
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- Run after the target version installs its schedules, as the owner of the four jobs.
-- Unchanged schedules retain their paused state across application startup.
DO $$
DECLARE
    compiler text;
    target_id bigint;
    enabled boolean;
BEGIN
    FOREACH compiler IN ARRAY ARRAY[
        'compile_textgen_stats_totals', 'compile_textgen_stats_models',
        'compile_imagegen_stats_totals', 'compile_imagegen_stats_models'
    ] LOOP
        -- STRICT aborts the whole operation on missing or duplicate jobs.
        SELECT jobid, active INTO STRICT target_id, enabled FROM cron.job
        WHERE database = current_database() AND username = current_user
          AND btrim(command) = format('CALL %s();', compiler);
        -- A 6.1.5 startup can recreate the model jobs with pg_cron's localhost default.
        UPDATE cron.job SET nodename = '' WHERE jobid = target_id AND nodename = 'localhost';
        IF NOT enabled THEN
            PERFORM cron.alter_job(target_id, active := true);
        END IF;
        IF NOT EXISTS (SELECT FROM cron.job WHERE jobid = target_id AND active AND nodename = '') THEN
            RAISE EXCEPTION 'Expected an active local socket job for % (job %)', compiler, target_id;
        END IF;
        RAISE NOTICE '% (job %) active', compiler, target_id;
    END LOOP;
END;
$$;
