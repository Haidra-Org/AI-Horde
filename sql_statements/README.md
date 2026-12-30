<!--
SPDX-FileCopyrightText: 2024 2022 Konstantinos Thoukydidis <mail@dbzer0.com>

SPDX-License-Identifier: AGPL-3.0-or-later
-->

## AI-Horde Database Information

The [accounting maintenance constants](../docs/reference/operational_constants.md#accounting-retention-and-archives)
identify partition widths, creation/drop lock waits and vacuum thresholds used by the event-table migrations and
their ongoing maintenance.

- postgresql >=15
- [pg_cron](https://github.com/citusdata/pg_cron)
- `5.1.16.txt` requires the `psql` client, because it uses `\gexec`. Apply it in one session with `-v ON_ERROR_STOP=1` and without `--single-transaction`, as described in [Kudos ledger operations](../docs/how-to/kudos_ledger_operations.md#converting-the-event-tables-to-partitions).
- `6.1.1.txt` is applied after deploying the application that includes it, unlike the other files. It rewrites `waiting_prompts` under an exclusive lock, which blocks submissions and pops until it finishes. It waits at most 3 seconds for the lock. Run it again if the wait times out.
- `6.1.6.txt` installs insert capture and seeds generation statistics before deployment. Run with
  `psql -v ON_ERROR_STOP=1 -f sql_statements/6.1.6.txt` outside a transaction. Follow the
  [archive and recovery guide](../docs/how-to/generation_statistics.md) for rotation and disk reclamation.


## `pg_cron` config

> **Warning**: All `.sql` files found in a directory deeper than `sql_statements/` will be dynamically run, not only the ones specifically identified in this document. Only place `.sql` files you intend to run in these directories. This does not apply to the `sql_statements` level (i.e., `sql_statements/4.35.1.sql` is not automatically run, but `sql_statements/cron/your_new_file.sql` will be.)

- `cron/`
    - `schedule_cron_job.sql`
      - Creates a stored procedure which schedules a new pg_cron job to execute a specified stored procedure at intervals defined by a cron schedule string, **if a job with the same command doesn't already exist**.
      - e.g., `CALL schedule_cron_job('0-59 * * * *', 'compile_imagegen_stats_totals');`
- `stored_procedures`
  - `compile_*gen_stats_*.sql`
    - These files defined stored procedures which populated the `compiled_*` tables and generally represent minute/hour/day/total statistics about generations.
  - `gen_stat_buckets.sql`
    - Captures inserts, folds committed events into per-model counters and supplies exact rolling figures.
      See [ADR 50](../docs/decisions/0050-compile-generation-statistics-from-sealed-hourly-buckets.md).
  - `cron_jobs/`
    - Schedules any stats compile jobs via `schedule_cron_job`.
