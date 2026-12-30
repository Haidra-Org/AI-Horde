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

Rehearse against a restored copy with representative writes. Verify backup recovery and inventory any other
consumers of raw tables. Views stay bound to the old heap on rename. Move dependent consumers to the archive
or rebind their views before release. Check for custom triggers, access grants, policies, non-serial keys and
writers attaching image children after the parent transaction. The rotation supports the stock serial schema
with image children in their parent's transaction. Adapt custom layouts before using it.

Record baseline and peak filesystem usage, WAL positions, standby lag, write latency and command times during
the rehearsal. Budget for counters, recent event rows, indexes, temporary files, WAL and the external copy.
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

   ```sh
   psql -v ON_ERROR_STOP=1 -f sql_statements/6.1.6.txt
   ```

2. Confirm both rows of `SELECT * FROM gen_stat_progress;` are ready. Deploy 6.1.6 together across instances.
   The peer contract changes to 1.1 because an older startup reinstalls the previous compiler. Confirm the
   four pg_cron jobs use the new schedules. Run the jobs directly to publish immediately.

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
preserves column order, PostgreSQL type metadata and nulls. UUIDs and enum labels use strings. Verify reads
every value back in primary key order. Keep an independent backup and protect completed files from changes.
Test the restore command on a recovery database with the matching application schema.

```sh
uv run --script tools/gen_stats_archive.py restore /mnt/archive/gen-0001 --schema archive_check
```

Once the files are durable, release the detached tables. This command repeats verification against the
source under a write lock on the frozen tables. A mismatch or dependency failure rolls back the entire release.
Keep the files and the receipt in `gen_stat_archives`. Compare relation sizes, API figures and new inserts again.

```sh
uv run --script tools/gen_stats_archive.py release /mnt/archive/gen-0001
```

The latest raw batch remains on the database until the next rotation. Continue normal database backups for
that interval. The API never opens the archive.

## Restore or roll back

For analysis or recovery, pass one or more batch directories to `restore`. It creates a new schema, checks
files and recreates keys and relationships. Use a fresh schema name for each attempt. Restore never changes
live counters.

Before any rotation, the old version can read the intact tables. Stop the new instances and compile jobs and
clear the four compiled tables before restarting the old version so it rebuilds its snapshots. After rotation,
stop writes and compile jobs, ensure enough space, then supply **every released batch** to the offline command.
Omit any still-detached batch. If nothing has been released, pass no directories.

```sh
uv run --script tools/gen_stats_archive.py rollback /mnt/archive/gen-0001 /mnt/archive/gen-0002
```

The command checks the complete manifest list against database receipts, holds the six live tables exclusively,
reloads released rows with capture disabled and copies any outstanding frozen batch. It preserves current rows,
reenables capture, clears snapshots and renames the receipt table and outstanding source tables with a
`_rollback` suffix. A failure rolls back the transaction. Confirm restored counts before starting the old
version. Publish with the old jobs and verify the endpoints. The old compiler resumes its ID lag. Keep the
archive chain for recovery. A later conversion starts a new full chain. Review retained rollback tables before
another rollback or schema migration.
