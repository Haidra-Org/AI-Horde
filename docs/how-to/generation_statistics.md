---
title: "Generation statistics operations"
summary: "Seed the statistics counters, verify API figures, rotate raw tables, preserve Parquet archives and recover history."
topics: [operations, generation]
order: 19
audience: operators
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Generation statistics operations

<!-- BEGIN GENERATED: topics (gen_doc_index.py) -->
Topics: [generation](../topics.md#generation), [operations](../topics.md#operations)
<!-- END GENERATED: topics -->

Use this procedure for an upgrade from 6.1.5 with intact raw history. A new database installs capture at
startup. If an experimental trim has already removed data, restore the complete source before seeding.
See [ADR 50](../decisions/0050-compile-generation-statistics-from-sealed-hourly-buckets.md) for the data model.

## Prepare the deployment

Run from the repository root. Set libpq connection settings such as `PGSERVICE` for both psql and the
standalone uv script. Check `SELECT current_database(), current_user, current_schema();` before making changes.
Use a trusted search path and the table owner. Keep credentials out of command lines. Mount durable storage
outside the database host. Restrict archive access like a database backup. Each batch contains identifiers,
client metadata and all image attachments.

Exercise the workflow on dev with representative writes. Verify backup recovery and inventory any other
consumers of raw tables. Views stay bound to the old heap on rename. Move dependent consumers to the archive
or rebind their views before release. Check for custom triggers, access grants, policies, non-serial keys and
writers attaching image children after the parent transaction. The rotation supports the stock serial schema
with image children in their parent's transaction. Adapt custom layouts before using it.

The first rotation creates new parent tables. Later rotations replace the active partitions. PostgreSQL
applies the creating role's default privileges to each new table. Rotation rolls back if the replacement
would gain or lose a grant, change a grant option or drop a column grant. For example, a reader with
`SELECT` on all six tables keeps access if the owner's defaults give it the same grant. On a mismatch,
review the grants with `\dp` and defaults with `\ddp` in psql. Changing default privileges can affect
other future tables in the schema. Resolve differences with the database owner before retrying.

Record baseline and peak filesystem usage, WAL positions, standby lag, write latency and command times during
migration and release. Budget for counters, recent event rows, indexes, temporary files, WAL and the external copy.
The first rotation reuses the old heaps. Space returns after release commits. A full rollback needs space for
all raw tables and their indexes again.

```sql
SELECT pg_database_size(current_database()), pg_current_wal_lsn();
SELECT relname, pg_total_relation_size(oid) AS bytes
FROM pg_class WHERE relnamespace = current_schema()::regnamespace AND relkind = 'r'
AND (relname LIKE '%gen_stats%' OR relname LIKE 'gen_stat_%') ORDER BY bytes DESC;
```

Use `pg_wal_lsn_diff` between recorded positions to estimate cluster-wide WAL generated. Sum manifest file
sizes for the external footprint and include any replicas or separately retained backups.

## Seed and validate

1. With the old application running, execute the following command. It installs capture before reading the
   old data. Each dataset seeds in one repeatable-read transaction. A failed dataset can be retried by rerunning
   the command. Large transactions can delay vacuum. Monitor disk and replica lag.

   The migration widens legacy 32-bit image monthly pixel-step and lifetime image counts.
   The file sets a lock timeout of 3 seconds. An open insert transaction can make the capture install wait, and every
   new statistics insert would queue behind it. After a lock timeout, run the command again.

   ```sh
   psql -v ON_ERROR_STOP=1 -f sql_statements/6.1.6.txt
   ```

2. Confirm both rows of `SELECT * FROM gen_stat_progress;` are ready. Pause the four statistics jobs
   and let running calls finish before switching versions. Deploy 6.1.6 together across instances.
   The peer contract changes to 1.1 because an older startup reinstalls the previous compiler.
   Startup updates existing schedules in place and preserves pauses. A missing job is created active.
   Keep snapshots unchanged until the cutover succeeds or the previous version has been restored.
   After either outcome, [resume and verify all four jobs](#resume-the-four-statistics-jobs).
   On 6.1.6 run the jobs directly to publish immediately.

   ```sql
   CALL compile_textgen_stats_totals();
   CALL compile_imagegen_stats_totals();
   CALL compile_textgen_stats_models();
   CALL compile_imagegen_stats_models();
   SELECT command, schedule, active FROM cron.job WHERE command LIKE '%gen_stats%';
   SELECT dataset, count(*) FROM gen_stat_events WHERE pending GROUP BY dataset;
   EXPLAIN (ANALYZE, BUFFERS) SELECT * FROM gen_stat_model_figures('text', now() AT TIME ZONE 'utc');
   ```

3. Check all four endpoints and snapshot ages. A one-time increase can reflect the previous 1,000-ID lag.
   Before the first rotation, compare all per-model counts and quantities to an independent raw scan.

   ```sh
   psql -v ON_ERROR_STOP=1 -f tools/check_gen_stats.sql
   ```

   Investigate mismatches before rotating. The check excludes pending events from its snapshot. Monitor that
   the pending queue drains. There is no waiting period between successful validation and rotation.

For an existing `65d73398` installation, rerun the migration before updating the compilers. It initializes
`last_source_id` on existing progress rows. After an earlier release with no live rows, zero is valid.
Check that lifetime figures survive and the first subsequent insert advances the cursor exactly once.
A database with past releases also needs matching `gen_stat_archive_counts` entries. If it predates those
receipts, reconstruct them from the original verified archives before another rotation. Never infer them
from the counters they are intended to check.

## Investigate a capture failure

A duplicate event ID or a pixel-step overflow leaves the raw row and its children intact when PostgreSQL
can record the failure. Inspect the warning and the queue with the following query.

```sql
SELECT dataset, source_id, error_code, failed_at FROM gen_stat_capture_failures ORDER BY failed_at;
```

The next refresh retries from the raw row. A persistent conflict rolls back the refresh and retains the
diagnostic. Inspect the raw record and event by dataset and ID and establish whether it has already been
counted before correcting the underlying cause. Never clear the queue to bypass a failed check. Rerun
the compile jobs and confirm recovery. Rotation refuses outstanding failures. Continue alerting on
`Submit statistics insert failed` and `Text generation statistic insert failed`. Other database errors, including a
failure to write the event table, can abort the statistics transaction after settlement and leave no raw record.

## Rotate and release

Pick a new directory for each batch. The path below is an example. Schedule this sequence from the ops host
at the frequency appropriate for your raw growth and recovery needs. Run each next command only on success.

```sh
uv run --script tools/gen_stats_archive.py rotate
uv run --script tools/gen_stats_archive.py export /mnt/archive/gen-0001
uv run --script tools/gen_stats_archive.py verify /mnt/archive/gen-0001
```

Rotation takes exclusive locks on six tables for metadata changes. A lock timeout rolls back the rotation.
It freezes all rows committed before the swap, including rows without a finish time. New inserts go into
fresh default partitions. The next rotation detaches those partitions together, regardless of event time.
One outstanding batch is allowed. Check `SELECT * FROM gen_stat_archives WHERE released_at IS NULL;` after
an interrupted run. Resume with export to a new directory or verify an already completed export.

The manifest identifies the batch and records counts, byte sizes and SHA-256 digests. Each Parquet file
preserves column order, PostgreSQL type metadata and nulls. UUIDs and enum labels use strings. An infinite timestamp
stops the export because the driver would convert it to a finite date. Keep the original frozen rows and
investigate before proceeding. Verify reads every value back in primary key order. Keep an independent backup
and protect completed files from changes.
Test the restore command on a recovery database with the matching application schema.

```sh
uv run --script tools/gen_stats_archive.py restore /mnt/archive/gen-0001 --schema archive_check
```

Copy the batch to a second location with separate deletion authority and independent failure modes.
The tool checks distinct files and their contents. It cannot verify storage independence. Run the four
compile jobs again if needed to cover the detached rows, then release the detached tables. The release is the only step that removes raw rows
from the database. It repeats verification against the source under a write lock on the frozen tables, and it stops when
any of these does not hold:

- The second copy is separate from the first, and every file read back from it matches the manifest.
- All four no-argument procedures have the `horde.gen_stat_compiler=2` setting. Installing 6.1.5 clears it.
- Both snapshots for each dataset include the detached batch. The lifetime totals and model counts agree with
  released batches, the detached batch and live rows through their respective source IDs. There is no age cutoff.
- For each model, the raw rows of all batches and the live tables equal the lifetime counters and pending events, in rows
  and in quantity.

A failed check rolls back the entire release and leaves the detached tables in place.
Keep the files and the receipt in `gen_stat_archives`. Compare relation sizes, API figures and new inserts again.

```sh
uv run --script tools/gen_stats_archive.py release /mnt/archive/gen-0001 /mnt/second-copy/gen-0001
```

The latest raw batch remains on the database until the next rotation. Continue normal database backups for
that interval. The API never opens the archive.

Keep the schema of the raw tables with the archive, including the `imagegenstate` enum. `pg_dump -t` leaves the enum out.

## Resume the four statistics jobs

After **either version** starts with jobs paused, run this as the job owner against the application database.
Keep the 6.1.6 tools available for this step even when deploying 6.1.5. Startup can leave jobs with
unchanged schedules inactive. Run this only once the target version has installed all four procedures.

```sh
psql -v ON_ERROR_STOP=1 -f tools/resume_gen_stats.sql
```

The command activates and checks exactly one job per compiler. It repairs the `localhost` default that
6.1.5 can leave on newly created jobs. An empty `nodename` selects the local socket. Missing or duplicate
jobs and unexpected hosts abort the transaction. Correct the configuration and retry on failure.
Verify four active jobs with empty host names and inspect
the next scheduled runs for success. Totals run every minute on both versions. Models run daily on 6.1.5
and every five minutes on 6.1.6. A manual compile alone does not verify that cron is running.

```sql
SELECT jobid, command, schedule, active, nodename FROM cron.job
WHERE database = current_database() AND username = current_user
  AND btrim(command) ~ '^CALL compile_(text|image)gen_stats_(models|totals)\(\);$'
ORDER BY command;
```

## Return to the previous version

For a planned return to 6.1.5, keep the 6.1.6 compilers installed while you pause submitters, other
statistics writers and compile jobs. Keep all instances and helpers stopped through the handoff.

```sh
uv run --script tools/gen_stats_archive.py prepare-downgrade
```

This waits for writers under table locks, drains committed events, republishes the four snapshots and checks
their lifetime figures and source IDs. It gives the verified snapshots positive sequence IDs so 6.1.5 can
extend them. A lock timeout or mismatch aborts the transaction. Resolve the cause and retry before starting
the older version. No raw reload is needed.

An ID can be allocated before a refresh and committed after it. Even an empty queue cannot prove a safe
handoff. PostgreSQL refuses to append to any snapshot that still has negative 6.1.6 IDs. A 6.1.6 refresh
after preparation reinstates that protection. Alert on `Unsafe legacy statistics handoff`. The previous
snapshot remains visible and can become stale. Restore 6.1.6 and repeat the coordinated downgrade.

Start 6.1.5 together across the fleet, then [resume and verify all four jobs](#resume-the-four-statistics-jobs)
before resuming traffic. Its compiler resumes its normal 1,000-ID lag. All rolling windows see
only rows since the last rotation. Keep capture installed and monitor pending event growth while 6.1.5 runs.
Suspend rotations and releases. On return to 6.1.6, [resume and verify all four jobs](#resume-the-four-statistics-jobs)
again, publish and confirm the queue drains and exact windows return.

## Restore or roll back the raw rows

For analysis or recovery, pass one or more batch directories to `restore`. It creates a new schema, checks
files and recreates keys and relationships. Use a fresh schema name for each attempt. Restore never changes
live counters.

The rollback command is for one case: the raw rows themselves have to be in the live tables again. Returning to the
previous version does not need it. Stop writes and compile jobs, ensure enough space, then supply **every released
batch** to the offline command. Omit any still-detached batch. If nothing has been released, pass no directories.
Detached rows are copied back, so the command needs free space for a second copy of them even before a release.

```sh
uv run --script tools/gen_stats_archive.py rollback /mnt/archive/gen-0001 /mnt/archive/gen-0002
```

The command checks the complete manifest list against database receipts, holds the six live tables exclusively,
reloads released rows with capture disabled and copies any outstanding frozen batch. It preserves current rows,
reenables capture, clears snapshots and renames the receipt table and outstanding source tables with a
`_rollback` suffix. A failure rolls back the transaction. Confirm restored counts before starting the old
version. [Resume and verify all four jobs](#resume-the-four-statistics-jobs), then verify the endpoints.
The old compiler resumes its ID lag. Keep the archive chain for recovery. A later conversion starts a new
full chain. Review and drop the retained rollback tables before another rollback, which refuses to run
while they exist, and before a schema migration.
