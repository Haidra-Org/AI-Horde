-- SPDX-FileCopyrightText: 2024 Tazlin <tazlin.on.github@gmail.com>
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

CREATE EXTENSION IF NOT EXISTS pg_cron;

CREATE OR REPLACE PROCEDURE schedule_cron_job(
  p_schedule TEXT,
  p_stored_procedure TEXT
)
LANGUAGE plpgsql
AS $$
DECLARE
  job_command TEXT := format(' CALL %s(); ', p_stored_procedure);
  existing_schedule TEXT;
  target_id BIGINT;
BEGIN
  SELECT schedule, jobid INTO existing_schedule, target_id FROM cron.job
  WHERE database = current_database() AND username = current_user
    AND btrim(command) = btrim(job_command);

  IF NOT FOUND THEN
    target_id := cron.schedule(p_schedule, job_command);
  ELSIF existing_schedule <> p_schedule THEN
    -- Replacing a paused job would publish a new snapshot during cutover.
    PERFORM cron.alter_job(target_id, schedule := p_schedule);
  END IF;

  -- Use the local socket on the first startup, including for newly created jobs.
  UPDATE cron.job SET nodename = '' WHERE jobid = target_id AND nodename <> '';
END $$;
