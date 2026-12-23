# SPDX-FileCopyrightText: 2022 Konstantinos Thoukydidis <mail@dbzer0.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from datetime import datetime
from pathlib import Path

from sqlalchemy.sql import text

import horde.classes.base.stats  # noqa 401
from horde.argparser import args
from horde.classes.base.account_link import IpSubjectAccountLink  # noqa: F401
from horde.classes.base.detection import Filter  # noqa 401
from horde.classes.base.kudos import (  # noqa 401
    KudosBalanceSnapshot,
    KudosLedger,
    KudosLedgerApplierState,
    KudosLedgerControl,
    KudosPartitioning,
    KudosReservation,
    KudosStatEvent,
    ensure_kudos_event_partitions,
)
from horde.classes.base.prompt_moderation import (  # noqa: F401
    PromptModerationEvent,
    PromptModerationNote,
)
from horde.classes.base.proxied_account import ProxiedAccountRestriction  # noqa: F401
from horde.classes.base.settings import HordeSettings
from horde.classes.base.style import Style
from horde.classes.base.team import Team  # noqa 401
from horde.classes.base.user import User
from horde.classes.base.worker import WorkerSuspicionEvent  # noqa 401

# noqa 401
from horde.classes.kobold.waiting_prompt import TextWaitingPrompt  # noqa 401
from horde.classes.kobold.worker import TextWorker  # noqa 401
from horde.classes.stable.interrogation import Interrogation  # noqa 401
from horde.classes.stable.interrogation_worker import InterrogationWorker  # noqa 401
from horde.classes.stable.known_image_models import KnownImageModel  # noqa 401

# Importing for DB creation
# noqa 401
from horde.classes.stable.waiting_prompt import ImageWaitingPrompt  # noqa 401
from horde.classes.stable.worker import ImageWorker  # noqa 401
from horde.flask import db
from horde.logger import logger
from horde.utils import hash_api_key

# Arbitrary constant identifying the schema-provisioning advisory lock.
_INIT_DB_LOCK_KEY = 0x484F52444501


def init_db(app):
    """Initialize database schema, run SQL procedures, and create default records.

    The entire body is serialized across concurrently booting instances with a
    Postgres advisory lock: without it, N instances hitting a fresh database race
    each other on non-atomic check-then-create DDL (CREATE TYPE for enums under
    ``create_all()``, ``CREATE OR REPLACE PROCEDURE``, and the pg_cron
    schedule upserts), producing unique-constraint violations or duplicate cron
    jobs. The lock is transaction-scoped on a dedicated connection so it is
    released even if provisioning raises.
    """
    with app.app_context(), db.engine.connect() as lock_conn:
        lock_conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _INIT_DB_LOCK_KEY})

        db.create_all()
        ensure_kudos_event_partitions(
            until=datetime.utcnow() + 2 * KudosPartitioning.DEFAULT_WIDTH,
            width=KudosPartitioning.DEFAULT_WIDTH,
        )
        db.session.commit()

        sql_statement_dir = Path(__file__).parent.parent.parent / "sql_statements"

        # The order of these directories is important. `cron` creates a stored procedure that is
        # used by queries in all other `cron_jobs/` directories.
        all_dirs_to_run = [
            "cron/",  # Must be first
            "stored_procedures/",
            "stored_procedures/cron_jobs/",
        ]

        all_dirs_to_run = [sql_statement_dir / dir for dir in all_dirs_to_run]

        with logger.catch(reraise=True):
            for dir in all_dirs_to_run:
                logger.info(f"Running files in {dir}")
                for file in dir.iterdir():
                    if file.suffix == ".sql":
                        logger.info(f"Running {file}")
                        with file.open() as f:
                            db.session.execute(text(f.read()))

            db.session.commit()

        if args.convert_flag == "roles":
            raise NotImplementedError("Role conversion not implemented")

        if args.convert_flag == "SQL":
            raise NotImplementedError("SQL conversion not implemented")

        anon = db.session.query(User).filter_by(oauth_id=User.ANONYMOUS_OAUTH_ID).first()
        if not anon:
            anon = User(
                id=0,
                username="Anonymous",
                oauth_id=User.ANONYMOUS_OAUTH_ID,
                api_key=hash_api_key("0000000000"),
                public_workers=True,
                concurrency=500,
            )
            anon.create()
        settings = HordeSettings.query.first()
        if not settings:
            settings = HordeSettings()
            db.session.add(settings)
            db.session.commit()


__all__ = [
    "ImageProcessingGeneration",
    "TextProcessingGeneration",
    "ImageWaitingPrompt",
    "TextWaitingPrompt",
    "Interrogation",
    "InterrogationWorker",
    "KnownImageModel",
    "User",
    "Team",
    "ImageWorker",
    "TextWorker",
    "HordeSettings",
    "Filter",
    "stats",
    "Style",
]
