# SPDX-FileCopyrightText: 2026 Tazlin
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""Verify the compiled generation statistics equal direct counts of the raw rows.

The compile procedures combine hourly counts and individual events at both window edges.
These tests store raw rows at chosen ages, run the procedures and compare
every figure with a count over the raw table at the snapshot's own cutoff.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy
from flask import Flask

STORED_PROCEDURES = Path(__file__).resolve().parents[2] / "sql_statements" / "stored_procedures"
"""The procedure files that application start installs. The cron schedules beside them need ``pg_cron``."""

PERIOD_SPANS: dict[str, timedelta] = {
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "month": timedelta(days=30),
}
"""The sliding windows of the published figures."""

AGES_AROUND_EVERY_WINDOW_EDGE: tuple[timedelta, ...] = (
    timedelta(seconds=5),
    timedelta(seconds=50),
    timedelta(seconds=75),
    timedelta(minutes=30),
    timedelta(minutes=58),
    timedelta(minutes=62),
    timedelta(hours=5),
    timedelta(hours=23, minutes=58),
    timedelta(hours=24, minutes=2),
    timedelta(days=3),
    timedelta(days=29, hours=23, minutes=58),
    timedelta(days=30, minutes=2),
    timedelta(days=45),
)
"""Ages on both sides of each window edge, in partial and whole hours."""

TABLES_TO_EMPTY: tuple[str, ...] = (
    "text_gen_stats",
    "image_gen_stats",
    "gen_stat_buckets",
    "gen_stat_model_totals",
    "gen_stat_events",
    "gen_stat_capture_failures",
    "compiled_text_gen_stats_totals",
    "compiled_text_gen_stats_models",
    "compiled_image_gen_stats_totals",
    "compiled_image_gen_stats_models",
)
"""Every table that the procedures read or write, emptied before each test."""


@pytest.fixture(scope="module", autouse=True)
def _stored_procedures(app: Flask) -> None:
    """Install the stored procedures into the test schema, as application start does."""
    from horde.flask import db

    with app.app_context():
        for procedure_file in sorted(STORED_PROCEDURES.glob("*.sql")):
            db.session.execute(sqlalchemy.text(procedure_file.read_text(encoding="utf-8")))
        db.session.commit()


@pytest.fixture(autouse=True)
def _empty_statistics(app: Flask) -> Iterator[None]:
    """Run each test inside an application context with empty statistics tables."""
    from horde.flask import db

    with app.app_context():
        db.session.execute(sqlalchemy.text(f"TRUNCATE {', '.join(TABLES_TO_EMPTY)} CASCADE"))
        db.session.execute(sqlalchemy.text("UPDATE gen_stat_progress SET last_source_id = 0"))
        db.session.commit()
        yield
        db.session.rollback()


def _store_text_generation(*, model: str, age: timedelta, max_length: int = 100) -> None:
    from horde.classes.kobold.genstats import TextGenerationStatistic
    from horde.flask import db

    db.session.add(
        TextGenerationStatistic(
            finished=datetime.utcnow() - age,
            model=model,
            max_length=max_length,
            max_context_length=2048,
            prompt_length=10,
        ),
    )
    db.session.commit()


def _store_image_generation(*, model: str, age: timedelta, width: int = 512, height: int = 512, steps: int = 20) -> None:
    from horde.classes.stable.genstats import ImageGenerationStatistic
    from horde.flask import db

    db.session.add(
        ImageGenerationStatistic(
            finished=datetime.utcnow() - age,
            model=model,
            width=width,
            height=height,
            steps=steps,
            cfg=7,
            sampler="k_euler",
            prompt_length=10,
            negprompt=False,
            img2img=False,
            hires_fix=False,
            tiling=False,
            nsfw=False,
        ),
    )
    db.session.commit()


def _call(procedure: str) -> None:
    from horde.flask import db

    db.session.execute(sqlalchemy.text(f"CALL {procedure}()"))
    db.session.commit()
    db.session.expire_all()


def _process_events(dataset: str) -> None:
    """Process committed events before querying the SQL function directly."""
    from horde.flask import db

    db.session.execute(sqlalchemy.text("SELECT process_gen_stats(:dataset)"), {"dataset": dataset})
    db.session.commit()


def _direct_counts(*, dataset: str, cutoff: datetime, model: str | None = None) -> dict[str, tuple[int, int]]:
    """Return ``(requests, quantity)`` per period, counted from the raw rows without the buckets."""
    from horde.flask import db

    counts: dict[str, tuple[int, int]] = {}
    spans: dict[str, timedelta | None] = {**PERIOD_SPANS, "total": None}
    for period, span in spans.items():
        row = db.session.execute(
            sqlalchemy.text(
                "SELECT COUNT(*), COALESCE(SUM(quantity), 0) FROM gen_stat_rows "
                "WHERE dataset = :dataset "
                "AND (CAST(:window_start AS TIMESTAMP) IS NULL OR (finished >= :window_start AND finished < :cutoff)) "
                "AND (CAST(:model AS TEXT) IS NULL OR model = :model)",
            ),
            {
                "dataset": dataset,
                "cutoff": cutoff,
                "window_start": None if span is None else cutoff - span,
                "model": model,
            },
        ).one()
        counts[period] = (int(row[0]), int(row[1]))
    return counts


def _latest_text_totals() -> dict[str, tuple[int, int]]:
    from horde.classes.kobold.genstats import CompiledTextGensStatsTotals
    from horde.flask import db

    snapshot = db.session.query(CompiledTextGensStatsTotals).order_by(CompiledTextGensStatsTotals.created.desc()).first()
    assert snapshot is not None
    return {period: (getattr(snapshot, f"{period}_requests"), getattr(snapshot, f"{period}_tokens")) for period in (*PERIOD_SPANS, "total")}


def _latest_text_cutoff() -> datetime:
    from horde.classes.kobold.genstats import CompiledTextGensStatsTotals
    from horde.flask import db

    cutoff = db.session.query(sqlalchemy.func.max(CompiledTextGensStatsTotals.created)).scalar()
    assert cutoff is not None
    return cutoff


class TestTextTotals:
    def test_every_period_equals_a_direct_count_of_the_raw_rows(self) -> None:
        for position, age in enumerate(AGES_AROUND_EVERY_WINDOW_EDGE):
            _store_text_generation(model=f"model-{position % 3}", age=age, max_length=100 + position)
        _process_events("text")

        _call("compile_textgen_stats_totals")

        assert _latest_text_totals() == _direct_counts(dataset="text", cutoff=_latest_text_cutoff())

    def test_compiling_again_counts_no_generation_twice(self) -> None:
        for age in AGES_AROUND_EVERY_WINDOW_EDGE:
            _store_text_generation(model="model-0", age=age)
        _process_events("text")

        _call("compile_textgen_stats_totals")
        _call("compile_textgen_stats_models")
        _call("compile_textgen_stats_totals")

        assert _latest_text_totals()["total"] == (len(AGES_AROUND_EVERY_WINDOW_EDGE), 100 * len(AGES_AROUND_EVERY_WINDOW_EDGE))

    def test_a_generation_stored_after_a_compile_is_counted_by_the_next_compile(self) -> None:
        _store_text_generation(model="model-0", age=timedelta(days=2))
        _call("compile_textgen_stats_totals")

        _store_text_generation(model="model-1", age=timedelta(seconds=1), max_length=7)
        _call("compile_textgen_stats_totals")

        totals = _latest_text_totals()
        assert totals["minute"] == (1, 7)
        assert totals["total"] == (2, 107)

    def test_no_generations_give_a_snapshot_of_zeros(self) -> None:
        _call("compile_textgen_stats_totals")

        assert set(_latest_text_totals().values()) == {(0, 0)}


class TestModelFigures:
    def test_text_models_report_their_own_day_month_and_total_counts(self) -> None:
        from horde.classes.kobold.genstats import CompiledTextGenStatsModels
        from horde.flask import db

        for position, age in enumerate(AGES_AROUND_EVERY_WINDOW_EDGE):
            _store_text_generation(model=f"model-{position % 3}", age=age)
        _store_text_generation(model="model-unused-for-a-year", age=timedelta(days=400))

        _process_events("text")

        _call("compile_textgen_stats_models")

        rows = db.session.query(CompiledTextGenStatsModels).all()
        cutoff = rows[0].created
        assert {row.model for row in rows} == {"model-0", "model-1", "model-2", "model-unused-for-a-year"}
        for row in rows:
            direct = _direct_counts(dataset="text", cutoff=cutoff, model=row.model)
            assert (row.day_requests, row.month_requests, row.total_requests) == (
                direct["day"][0],
                direct["month"][0],
                direct["total"][0],
            )

    def test_image_figures_count_images_and_pixelsteps_and_mark_known_models(self) -> None:
        from horde.classes.stable.genstats import CompiledImageGenStatsModels, CompiledImageGenStatsTotals
        from horde.classes.stable.known_image_models import KnownImageModel
        from horde.flask import db

        known_model = db.session.query(KnownImageModel).first()
        if known_model is None:
            known_model = KnownImageModel(
                name="known-model",
                baseline="stable_diffusion_1",
                inpainting=False,
                version="1",
                style="generalist",
                tags=[],
                nsfw=False,
                config={},
            )
            db.session.add(known_model)
            db.session.commit()
        for position, age in enumerate(AGES_AROUND_EVERY_WINDOW_EDGE):
            _store_image_generation(
                model=known_model.name if position % 2 else "unlisted-model",
                age=age,
                width=512 + 64 * position,
            )
        _process_events("image")

        _call("compile_imagegen_stats_totals")
        _call("compile_imagegen_stats_models")

        totals = db.session.query(CompiledImageGenStatsTotals).order_by(CompiledImageGenStatsTotals.created.desc()).first()
        assert totals is not None
        direct = _direct_counts(dataset="image", cutoff=totals.created)
        assert {period: (getattr(totals, f"{period}_images"), getattr(totals, f"{period}_pixels")) for period in direct} == direct

        model_rows = db.session.query(CompiledImageGenStatsModels).all()
        assert {row.model_name: row.model_state for row in model_rows} == {
            known_model.name: "known",
            "unlisted-model": "custom",
        }
        for row in model_rows:
            direct_for_model = _direct_counts(dataset="image", cutoff=row.created, model=row.model_name)
            assert (row.day_images, row.month_images, row.total_images) == (
                direct_for_model["day"][0],
                direct_for_model["month"][0],
                direct_for_model["total"][0],
            )

    @pytest.mark.parametrize("minutes_past_the_hour", [0, 20])
    def test_a_window_that_starts_on_an_hour_or_inside_one_counts_each_row_once(self, minutes_past_the_hour: int) -> None:
        from horde.flask import db

        for age in AGES_AROUND_EVERY_WINDOW_EDGE:
            _store_text_generation(model="model-0", age=age)
        _process_events("text")
        cutoff = datetime.utcnow().replace(minute=0, second=0, microsecond=0) + timedelta(minutes=minutes_past_the_hour)

        figures = (
            db.session.execute(
                sqlalchemy.text("SELECT * FROM gen_stat_model_figures('text', :cutoff)"),
                {"cutoff": cutoff},
            )
            .mappings()
            .one()
        )

        direct = _direct_counts(dataset="text", cutoff=cutoff)
        assert {period: (figures[f"{period}_requests"], figures[f"{period}_quantity"]) for period in direct} == direct


def test_late_transaction_is_counted_once_and_snapshots_are_replaced():
    from horde.flask import db

    _store_text_generation(model="same", age=timedelta(days=90))
    with db.engine.connect() as writer:
        writer.execute(
            sqlalchemy.text(
                "INSERT INTO text_gen_stats (finished, model, max_length, max_context_length, prompt_length, "
                "client_agent, bridge_agent, state) "
                "VALUES ('2000-02-03 10:00', 'same', 11, 512, 3, 'test', 'worker', 'OK')"
            )
        )
        _call("compile_textgen_stats_totals")
        assert _latest_text_totals()["total"] == (1, 100)
        writer.commit()
    for _ in range(2):
        _call("compile_textgen_stats_models")
        _call("compile_textgen_stats_totals")
    assert _latest_text_totals()["total"] == (2, 111)
    assert db.session.execute(sqlalchemy.text("SELECT total_requests FROM compiled_text_gen_stats_models")).scalars().all() == [2]
    assert db.session.execute(sqlalchemy.text("SELECT count(*) FROM gen_stat_events")).scalar_one() == 0


def test_future_rows_are_excluded_from_rolling_windows():
    _store_text_generation(model="future", age=timedelta(hours=-2))
    _call("compile_textgen_stats_totals")
    assert _latest_text_totals() == _direct_counts(dataset="text", cutoff=_latest_text_cutoff())


def test_daily_compaction_preserves_totals():
    from horde.flask import db

    _store_text_generation(model="m", age=timedelta(days=32))
    _call("compile_textgen_stats_totals")
    db.session.execute(
        sqlalchemy.text(
            "UPDATE gen_stat_progress SET compacted_before = '1999-01-01' WHERE dataset = 'text'; "
            "INSERT INTO gen_stat_buckets VALUES ('text','2000-01-02 01:00','m',1,1), ('text','2000-01-02 14:00','m',1,2); "
            "UPDATE gen_stat_model_totals SET requests = requests+2, quantity = quantity+3 WHERE dataset = 'text'"
        )
    )
    _call("compile_textgen_stats_totals")
    assert _latest_text_totals()["total"] == (3, 103)
    assert db.session.execute(
        sqlalchemy.text("SELECT requests, quantity FROM gen_stat_buckets WHERE bucket_start = '2000-01-02'")
    ).one() == (2, 3)


@pytest.mark.parametrize("dataset", ["text", "image"])
def test_the_previous_compiler_can_extend_a_snapshot_without_the_older_raw_rows(dataset: str) -> None:
    """The previous compiler adds the raw rows above ``last_stat_id`` to the newest snapshot's lifetime figures."""
    from horde.flask import db

    store = _store_text_generation if dataset == "text" else _store_image_generation
    count = "total_requests" if dataset == "text" else "total_images"
    for age in (timedelta(days=45), timedelta(days=3), timedelta(seconds=5)):
        store(model="kept", age=age)
    for figures in ("totals", "models"):
        _call(f"compile_{dataset}gen_stats_{figures}")
    # The rows of a released batch are only in the archive.
    db.session.execute(sqlalchemy.text(f"DELETE FROM {dataset}_gen_stats"))
    store(model="kept", age=timedelta(seconds=1))
    for figures in ("totals", "models"):
        extended = db.session.execute(
            sqlalchemy.text(
                f"SELECT {count} + (SELECT count(*) FROM {dataset}_gen_stats WHERE id > last_stat_id) "
                f"FROM compiled_{dataset}_gen_stats_{figures}",
            ),
        ).scalar_one()
        assert extended == 4


def test_event_key_collision_keeps_image_and_children_and_blocks_rotation():
    import psycopg2

    from horde.flask import db
    from tests.integration.test_gen_stats_archive import IMAGE
    from tools import gen_stats_archive as archive

    with db.engine.connect() as connection:
        conn = connection.connection.driver_connection
        with conn, conn.cursor() as cur:
            # Reproduce the duplicate projection key from the ops review, without racing a sequence.
            cur.execute("INSERT INTO gen_stat_events VALUES ('image', -42, now(), 'orphan', 1, true)")
            cur.execute(IMAGE.replace("stats(finished", "stats(id, finished").replace("VALUES (now()", "VALUES (-42, now()"))
            cur.execute("INSERT INTO image_gen_stats_loras(imgstat_id,lora) VALUES (-42, 'attached')")
        with pytest.raises(psycopg2.Error, match="capture failures"):
            archive.run(conn, "rotate", [])
        with pytest.raises(psycopg2.errors.UniqueViolation), conn, conn.cursor() as cur:
            cur.execute("CALL compile_imagegen_stats_totals()")
        with conn, conn.cursor() as cur:
            cur.execute("SELECT dataset,source_id,error_code FROM gen_stat_capture_failures")
            assert cur.fetchall() == [("image", -42, "23505")]
            cur.execute("SELECT lora FROM image_gen_stats_loras JOIN image_gen_stats ON imgstat_id=image_gen_stats.id")
            assert cur.fetchall() == [("attached",)]
            # Only the synthetic orphan can be discarded. The real event must be replayed once.
            cur.execute("DELETE FROM gen_stat_events WHERE model='orphan'")
            cur.execute("CALL compile_imagegen_stats_totals()")
            cur.execute("CALL compile_imagegen_stats_totals()")
            cur.execute("SELECT total_images,total_pixels FROM compiled_image_gen_stats_totals")
            assert cur.fetchall() == [(1, 8192 * 8192 * 100)]
            cur.execute("SELECT count(*) FROM gen_stat_capture_failures")
            assert cur.fetchone() == (0,)


def test_downgrade_drains_out_of_order_commits():
    import psycopg2

    from horde.flask import db
    from tests.integration.test_gen_stats_archive import TEXT
    from tools import gen_stats_archive as archive

    with db.engine.connect() as writer, db.engine.connect() as operator:
        conn = operator.connection.driver_connection
        late = writer.connection.driver_connection
        with late, late.cursor() as cur:
            cur.execute(TEXT, ("now",))
            with conn, conn.cursor() as other:
                other.execute(TEXT + " RETURNING id", ("now",))
                higher = other.fetchone()[0]
                other.execute("CALL compile_textgen_stats_totals()")
                other.execute("CALL compile_textgen_stats_models()")
                other.execute("SELECT total_requests, last_stat_id FROM compiled_text_gen_stats_totals")
                assert other.fetchone() == (1, higher)
            with pytest.raises(psycopg2.errors.LockNotAvailable):
                archive.run(conn, "prepare-downgrade", [])
            # A legacy append must fail even before the lower ID is visible.
            with pytest.raises(psycopg2.errors.RaiseException, match="Unsafe legacy statistics handoff"), conn, conn.cursor() as cur:
                cur.execute("INSERT INTO compiled_text_gen_stats_totals SELECT * FROM compiled_text_gen_stats_totals WHERE false")
        # Totals can drain the queue while the model snapshot still lacks the lower ID.
        with conn, conn.cursor() as cur:
            cur.execute("CALL compile_textgen_stats_totals()")
        with pytest.raises(psycopg2.errors.RaiseException, match="Unsafe legacy statistics handoff"), conn, conn.cursor() as cur:
            cur.execute("INSERT INTO compiled_text_gen_stats_models SELECT * FROM compiled_text_gen_stats_models WHERE false")
        archive.run(conn, "prepare-downgrade", [])
        with conn, conn.cursor() as cur:
            for kind in ("models", "totals"):
                cur.execute(f"SELECT total_requests, last_stat_id FROM compiled_text_gen_stats_{kind} WHERE id > 0")
                assert cur.fetchall() == [(2, higher)]
            cur.execute("SELECT total_images,last_stat_id FROM compiled_image_gen_stats_totals")
            assert cur.fetchall() == [(0, 0)]


def test_capture_writes_share_the_raw_transaction_id():
    from horde.flask import db

    _store_text_generation(model="text", age=timedelta(seconds=1))
    _store_image_generation(model="image", age=timedelta(seconds=1))
    for dataset in ("text", "image"):
        assert db.session.execute(
            sqlalchemy.text(
                f"SELECT r.xmin = e.xmin FROM {dataset}_gen_stats r JOIN gen_stat_events e ON e.source_id = r.id AND e.dataset = :dataset"
            ),
            {"dataset": dataset},
        ).scalar_one()


def test_cron_startup_preserves_pauses_and_repairs_local_connections():
    """Exercise the real scheduler in a transaction that rolls back before any job can run."""
    from horde.flask import db

    scheduler = STORED_PROCEDURES.parent / "cron" / "schedule_cron_job.sql"
    schedules = STORED_PROCEDURES / "cron_jobs" / "cron_stats.sql"
    resume = STORED_PROCEDURES.parents[1] / "tools" / "resume_gen_stats.sql"
    with db.engine.connect() as conn:
        if not conn.scalar(sqlalchemy.text("SELECT current_setting('cron.database_name', true) = current_database()")):
            pytest.skip("Requires the pg_cron database")
        conn.execute(sqlalchemy.text(scheduler.read_text(encoding="utf-8")))
        unrelated = conn.scalar(sqlalchemy.text("SELECT cron.schedule('0 0 * * *', 'SELECT 1')"))
        conn.execute(sqlalchemy.text("UPDATE cron.job SET nodename = 'other-host' WHERE jobid = :id"), {"id": unrelated})
        jobs = sqlalchemy.text(
            "SELECT jobid, command, schedule, active, nodename FROM cron.job "
            "WHERE database = current_database() AND username = current_user AND command LIKE '%gen_stats_%' ORDER BY jobid",
        )
        install = sqlalchemy.text(schedules.read_text(encoding="utf-8"))
        conn.execute(install)
        initial = conn.execute(jobs).all()
        assert len(initial) == 4
        assert all(row.active and row.nodename == "" for row in initial)

        # Reproduce the daily 6.1.5 model schedule with all four jobs paused.
        for row in initial:
            schedule = "0 1 1-31 * *" if "models" in row.command else row.schedule
            conn.execute(
                sqlalchemy.text("SELECT cron.alter_job(:id, schedule := :schedule, active := false)"),
                {"id": row.jobid, "schedule": schedule},
            )
        conn.execute(install)
        assert conn.execute(jobs).all() == [(r.jobid, r.command, r.schedule, False, "") for r in initial]

        # An unexpected host aborts the entire resume, including earlier activations.
        reactivate = sqlalchemy.text(resume.read_text(encoding="utf-8"))
        with pytest.raises(sqlalchemy.exc.DBAPIError, match="Expected an active local socket job"), conn.begin_nested():
            conn.execute(sqlalchemy.text("UPDATE cron.job SET nodename = 'other-host' WHERE jobid = :id"), {"id": initial[-1].jobid})
            conn.execute(reactivate)
        assert all(not row.active for row in conn.execute(jobs))

        # A single legacy startup can also leave an already active job on localhost.
        conn.execute(
            sqlalchemy.text("UPDATE cron.job SET nodename = 'localhost', active = true WHERE jobid = :id"), {"id": initial[0].jobid}
        )
        conn.execute(reactivate)
        assert conn.execute(jobs).all() == initial
        assert conn.scalar(sqlalchemy.text("SELECT nodename FROM cron.job WHERE jobid = :id"), {"id": unrelated}) == "other-host"


def test_image_quantity_overflow_retains_the_source_and_records_failure():
    from horde.flask import db

    _store_image_generation(model="overflow", age=timedelta(seconds=1), width=2**30, height=2**30, steps=10)
    assert db.session.execute(
        sqlalchemy.text(
            "SELECT r.model, f.error_code FROM image_gen_stats r JOIN gen_stat_capture_failures f ON f.dataset='image' AND f.source_id=r.id"
        )
    ).one() == ("overflow", "22003")
    assert db.session.execute(sqlalchemy.text("SELECT count(*) FROM gen_stat_events")).scalar_one() == 0
