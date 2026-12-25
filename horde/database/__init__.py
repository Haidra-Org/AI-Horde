# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from horde.database.classes import CachedPasskeys

_cached_passkeys: Optional["CachedPasskeys"] = None


def set_cached_passkeys(cached_passkeys: "CachedPasskeys"):
    """Sets the cached passkeys object. Called from start_background_threads() to initialize the global variable."""
    global _cached_passkeys
    _cached_passkeys = cached_passkeys


def get_cached_passkeys() -> "CachedPasskeys":
    """Returns the cached passkeys object. This is used in request_utils to check if a passkey is known."""
    if _cached_passkeys is None:
        raise Exception("CachedPasskeys not initialized yet")

    return _cached_passkeys


def start_background_threads():
    """Start all periodic background threads. Called from create_app() in non-test mode."""
    import horde.database.threads as threads
    from horde.argparser import args
    from horde.database.classes import CachedPasskeys, Quorum
    from horde.logger import logger
    from horde.supporter_tiers import SUPPORTER_REFRESH_INTERVAL_SECONDS, SupportService
    from horde.threads import PrimaryTimedFunction
    from horde.worker_rows import WORKER_ROWS_ROLLING_INTERVAL_SECONDS

    quorum = Quorum(1, threads.get_quorum)
    PrimaryTimedFunction(1, threads.store_prioritized_wp_queue, quorum=quorum)
    # /v2/workers is served straight from this cache and workers change their advertised models/parameters often,
    # so keep the snapshot near-realtime. The job is a few set-based queries (see threads.store_worker_list).
    PrimaryTimedFunction(2, threads.store_worker_list, quorum=quorum)
    # Rewrites a bounded chunk of every registered worker's stored details rows, so rows of workers that changed
    # without being marked dirty are refreshed once per pass (see horde.worker_rows).
    PrimaryTimedFunction(WORKER_ROWS_ROLLING_INTERVAL_SECONDS, threads.refresh_worker_rows_rolling, quorum=quorum)
    # Copies the columns that order and filter the paged worker list into worker_list_entries, whose indexes serve
    # the page query, and reconciles the row store with the registered workers (see threads.refresh_worker_list_entries).
    PrimaryTimedFunction(
        threads.WORKER_LIST_ENTRIES_REFRESH_INTERVAL_SECONDS,
        threads.refresh_worker_list_entries,
        quorum=quorum,
    )
    PrimaryTimedFunction(20, threads.store_worker_performances, quorum=quorum)
    PrimaryTimedFunction(10, threads.store_available_models, quorum=quorum)
    if not args.check_prompts:
        PrimaryTimedFunction(60, threads.check_waiting_prompts, quorum=quorum)
    PrimaryTimedFunction(60, threads.check_interrogations, quorum=quorum)
    PrimaryTimedFunction(SUPPORTER_REFRESH_INTERVAL_SECONDS[SupportService.PATREON], threads.store_patreon_members, quorum=quorum)
    PrimaryTimedFunction(SUPPORTER_REFRESH_INTERVAL_SECONDS[SupportService.STRIPE], threads.store_stripe_members, quorum=quorum)
    PrimaryTimedFunction(3600, threads.assign_monthly_kudos, quorum=quorum)
    # The applier is the single writer of the materialized kudos balances; it runs
    # frequently to keep applier lag within a few seconds.
    PrimaryTimedFunction(3, threads.apply_kudos_ledger, quorum=quorum)
    # Retention makes at most one partition transition per tick and holds its own
    # advisory lock, so a slow export never delays the applier above.
    PrimaryTimedFunction(60, threads.kudos_retention_tick, quorum=quorum)
    # Archive housekeeping runs on its own threads, so a slow object store does not stretch the retention tick.
    # The threads wake often and each job runs only when its interval has passed, see KUDOS_ARCHIVE_JOB_WAKE_INTERVAL.
    PrimaryTimedFunction(
        threads.KUDOS_ARCHIVE_JOB_WAKE_INTERVAL.total_seconds(),
        threads.reconcile_kudos_archive_catalog,
        quorum=quorum,
    )
    PrimaryTimedFunction(
        threads.KUDOS_ARCHIVE_JOB_WAKE_INTERVAL.total_seconds(),
        threads.abort_stale_kudos_archive_uploads,
        quorum=quorum,
    )
    # The quorum node is the only writer of workers.speed: submits merely append a
    # performance sample, and this folds the samples into the materialized rolling
    # average. The interval bounds how stale a pop-side speed reading can be.
    PrimaryTimedFunction(30, threads.refresh_worker_speeds, quorum=quorum)
    PrimaryTimedFunction(60, threads.store_totals, quorum=quorum)
    PrimaryTimedFunction(60, threads.prune_stats, quorum=quorum)
    # Each tick drains up to RETENTION_MAX_CATCHUP_CYCLES bounded passes, so a backlog clears within hours and a
    # fresh row meets its window within minutes of becoming due. Rows under moderation action never get a retention
    # flag, so every pass rescans them; see CLEANUP_BATCH_SIZE.
    PrimaryTimedFunction(60, threads.apply_moderation_retention, quorum=quorum)
    # Captured prompt text waits in the database until this moves it to object storage; requests never wait on the
    # store. While the store is reachable, the interval bounds how long text stays in the row.
    PrimaryTimedFunction(5, threads.upload_moderation_evidence_text, quorum=quorum)
    PrimaryTimedFunction(3600, threads.prune_compiled_stats, quorum=quorum)
    # Each tick deletes one bounded batch, so a day's expired links clear within minutes at the usual volume.
    PrimaryTimedFunction(60, threads.purge_account_links, quorum=quorum)
    PrimaryTimedFunction(10, threads.increment_extra_priority, quorum=quorum)
    PrimaryTimedFunction(10, threads.store_compiled_filter_regex, quorum=quorum)
    PrimaryTimedFunction(10, threads.store_compiled_filter_regex_replacements, quorum=quorum)
    PrimaryTimedFunction(60, threads.publish_model_reference_snapshot, quorum=quorum)
    PrimaryTimedFunction(300, threads.store_known_image_models, quorum=quorum)
    set_cached_passkeys(CachedPasskeys(5, threads.refresh_passkeys))

    if args.reload_all_caches:
        logger.info("store_prioritized_wp_queue()")
        threads.store_prioritized_wp_queue()
        logger.info("store_worker_list()")
        threads.store_worker_list()
        logger.info("store_totals()")
        threads.store_totals()
        logger.info("store_patreon_members()")
        threads.store_patreon_members()
        logger.info("store_stripe_members()")
        threads.store_stripe_members()
        logger.info("store_compiled_filter_regex()")
        threads.store_compiled_filter_regex()
        logger.info("store_compiled_filter_regex_replacements()")
        threads.store_compiled_filter_regex_replacements()
        logger.info("store_available_models()")
        threads.store_available_models()
        logger.info("store_known_image_models()")
        threads.store_known_image_models()
