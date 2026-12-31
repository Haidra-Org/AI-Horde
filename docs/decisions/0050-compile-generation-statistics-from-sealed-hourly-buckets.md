---
status: proposed
date: 2026-12-30
---

<!--
SPDX-FileCopyrightText: 2026 Tazlin

SPDX-License-Identifier: AGPL-3.0-or-later
-->

# Separate generation statistics from the raw archive

## Context and Problem Statement

The production database measured 180 GiB after the unused index removal on 2026-12-30. About 134 GiB was
generation data. The public statistics endpoints need exact minute, hour, day and 30-day figures and lifetime
totals. They do not use most of the fields stored for later analysis. A previous daily model job left users
looking at yesterday's figures. Lifetime counts depended on a surviving snapshot and a lagging ID watermark.

## Decision Drivers

- Retain every original field and image relationship outside PostgreSQL when reclaiming space.
- Preserve rolling windows and update model figures more frequently.
- Allow immediate backfill and rotation without guessing when late transactions finish.

## Considered Options

- Repeated scans over recent raw rows plus a historical baseline.
- Hourly aggregates with rounded window edges and periodic recounts.
- Transactional insert capture, compact counters and independently rotated raw data.

## Decision Outcome

Use transactional capture. Each parent insert normally adds a narrow event with its source ID, dataset,
finish time, model and quantity. A duplicate event ID or overflowing pixel-step calculation records a retry
against the raw source in the same transaction. Outstanding failures block rotation. The normal insert shares
the raw row's transaction ID. Under a per-dataset lock, a refresh marks visible pending events processed and adds their
contributions to hourly counts and lifetime totals. A transaction committing later remains pending. All states
count. A missing finish time contributes only to lifetime totals. Future times count toward lifetime totals
and enter rolling windows when their timestamp falls inside the window.

Each window is half open, from cutoff minus its duration up to the cutoff. The first and last partial hours
come from processed events. Whole hours come from counters. The refresh keeps events back to midnight UTC
on the day containing the oldest edge. It combines earlier hours into one row per model per UTC day, stored
at midnight. This leaves the current day of the 30-day edge at hourly precision. No age of raw record is
required for publication. Each compile replaces its own result set atomically.

Rotate all six append-only tables together. The first rotation leaves the existing heaps in place for export.
Later rotations detach the active partitions. The exporter reads immutable sets of committed records, including
any late arrivals in the next batch. It verifies original rows against typed Parquet files before dropping the
detached tables. See [Generation statistics operations](../how-to/generation_statistics.md).

### Consequences

- The insert path gains a narrow indexed write. The compile jobs update pending flags, maintain counters and
  replace snapshots. Model refreshes still write one row per historical model.
- PostgreSQL stores recent projections, daily history, lifetime counts, pending work and raw data since rotation.
  Raw growth depends on the operator's archive schedule. Daily history grows with distinct model-days.
- A separate archive needs durable storage and backups. A release requires a second copy, snapshots covering the
  batch and a comparison of lifetime counters plus pending events with archived and live data per model.
- A coordinated downgrade drains writers and republishes a complete ID watermark for 6.1.5. This avoids
  restoring the raw archive. The old compiler can append only after preparation converts negative snapshot
  IDs to positive sequence IDs. It sees only rows since the last rotation for rolling windows.

## Pros and Cons of the Options

A raw baseline is simpler but leaves repeated full-window scans. Whole-hour rounding loses information and a
fixed recount period can miss arbitrarily late commits. Transactional capture adds write cost while preserving
the exact edges and allowing independent archival.

## Confirmation

The PostgreSQL tests compare snapshots to direct counts, exercise a writer committing across a refresh and
check compaction. Archive tests migrate twice, rotate multiple times, reject altered files with matching counts,
restore the six tables and exercise rollback. Measure production cost during the monitored migration.

## More Information

[ADR 42](0042-roll-up-statistics-and-archive-currency-after-the-online-window.md) covers the related accounting
archive. [Operational constants](../reference/operational_constants.md#generation-statistics) lists the schedules.
