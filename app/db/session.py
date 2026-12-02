from collections.abc import AsyncGenerator

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db.models import Base

settings = get_settings()

_connect_args: dict = {}
if settings.database_url.startswith("sqlite"):
    # Wait up to 30s on lock instead of failing immediately (week_plan + live_set concurrent)
    _connect_args["timeout"] = 30

engine = create_async_engine(
    settings.database_url,
    echo=False,
    connect_args=_connect_args,
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


@event.listens_for(engine.sync_engine, "connect")
def _sqlite_pragma(dbapi_connection, _connection_record) -> None:  # noqa: ANN001
    if not settings.database_url.startswith("sqlite"):
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


async def init_db() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _add_missing_columns(conn)


async def ensure_coach_usage_finish_reason(conn, usage_cols: set[str] | None = None) -> None:
    """Add coach_usage_logs.finish_reason when missing. Safe to run twice."""
    cols = usage_cols
    if cols is None or "finish_reason" not in cols:
        result = await conn.execute(text("PRAGMA table_info(coach_usage_logs)"))
        cols = {row[1] for row in result}
    if cols and "finish_reason" not in cols:
        await conn.execute(
            text("ALTER TABLE coach_usage_logs ADD COLUMN finish_reason VARCHAR(32)")
        )


async def _add_missing_columns(conn) -> None:
    result = await conn.execute(text("PRAGMA table_info(session_sets)"))
    cols = {row[1] for row in result}
    if "set_number" not in cols:
        await conn.execute(text("ALTER TABLE session_sets ADD COLUMN set_number INTEGER DEFAULT 0"))
    if "drop_index" not in cols:
        await conn.execute(text("ALTER TABLE session_sets ADD COLUMN drop_index INTEGER DEFAULT 0"))
    if "duration_sec" not in cols:
        await conn.execute(text("ALTER TABLE session_sets ADD COLUMN duration_sec INTEGER"))
    # Rest boundaries. Old rows stay NULL: created_at is the post-RPE insert,
    # not the end of the set, so historical rest cannot be recomputed.
    if "set_finished_at" not in cols:
        await conn.execute(
            text("ALTER TABLE session_sets ADD COLUMN set_finished_at DATETIME")
        )
    if "next_set_started_at" not in cols:
        await conn.execute(
            text("ALTER TABLE session_sets ADD COLUMN next_set_started_at DATETIME")
        )
    if "rest_sec" not in cols:
        await conn.execute(text("ALTER TABLE session_sets ADD COLUMN rest_sec INTEGER"))

    result = await conn.execute(text("PRAGMA table_info(template_exercises)"))
    te_cols = {row[1] for row in result}
    if te_cols and "machine_name" not in te_cols:
        await conn.execute(
            text("ALTER TABLE template_exercises ADD COLUMN machine_name VARCHAR(128)")
        )
    if te_cols and "superset_pair_key" not in te_cols:
        await conn.execute(
            text("ALTER TABLE template_exercises ADD COLUMN superset_pair_key VARCHAR(64)")
        )
    if te_cols and "bodyweight" not in te_cols:
        await conn.execute(
            text("ALTER TABLE template_exercises ADD COLUMN bodyweight BOOLEAN DEFAULT 0")
        )
    if te_cols and "timed" not in te_cols:
        await conn.execute(
            text("ALTER TABLE template_exercises ADD COLUMN timed BOOLEAN DEFAULT 0")
        )
    if te_cols and "muscle_groups" not in te_cols:
        await conn.execute(
            text("ALTER TABLE template_exercises ADD COLUMN muscle_groups TEXT")
        )

    result = await conn.execute(text("PRAGMA table_info(exercise_archive)"))
    arch_cols = {row[1] for row in result}
    if arch_cols and "machine_name" not in arch_cols:
        await conn.execute(
            text("ALTER TABLE exercise_archive ADD COLUMN machine_name VARCHAR(128)")
        )
    if arch_cols and "superset_pair_key" not in arch_cols:
        await conn.execute(
            text("ALTER TABLE exercise_archive ADD COLUMN superset_pair_key VARCHAR(64)")
        )
    if arch_cols and "bodyweight" not in arch_cols:
        await conn.execute(
            text("ALTER TABLE exercise_archive ADD COLUMN bodyweight BOOLEAN DEFAULT 0")
        )
    if arch_cols and "timed" not in arch_cols:
        await conn.execute(
            text("ALTER TABLE exercise_archive ADD COLUMN timed BOOLEAN DEFAULT 0")
        )
    if arch_cols and "muscle_groups" not in arch_cols:
        await conn.execute(
            text("ALTER TABLE exercise_archive ADD COLUMN muscle_groups TEXT")
        )
    if arch_cols and "owner_user_id" not in arch_cols:
        await conn.execute(
            text(
                "ALTER TABLE exercise_archive ADD COLUMN owner_user_id "
                "INTEGER REFERENCES users(id) ON DELETE CASCADE"
            )
        )
    # Shared name unique + personal (owner, name) unique. Drop old unique on name_key.
    idx_rows = (
        await conn.execute(text("PRAGMA index_list(exercise_archive)"))
    ).fetchall()
    for row in idx_rows:
        # row: seq, name, unique, origin, partial
        name = row[1]
        unique = row[2]
        if unique and name and "name_key" in name.lower():
            await conn.execute(text(f'DROP INDEX IF EXISTS "{name}"'))
    # Also drop sqlite auto unique index from UNIQUE column constraint if present
    await conn.execute(text("DROP INDEX IF EXISTS ix_exercise_archive_name_key"))
    await conn.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_archive_shared_name "
            "ON exercise_archive(name_key) WHERE owner_user_id IS NULL"
        )
    )
    await conn.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_archive_personal_name "
            "ON exercise_archive(owner_user_id, name_key) "
            "WHERE owner_user_id IS NOT NULL"
        )
    )
    await conn.execute(
        text(
            "CREATE INDEX IF NOT EXISTS ix_exercise_archive_owner "
            "ON exercise_archive(owner_user_id)"
        )
    )

    result = await conn.execute(text("PRAGMA table_info(user_exercise_state)"))
    cols = {row[1] for row in result}
    if "note" not in cols:
        await conn.execute(text("ALTER TABLE user_exercise_state ADD COLUMN note TEXT"))
    for col, ddl in (
        ("pinned_weight", "FLOAT"),
        ("pinned_at", "DATETIME"),
        ("pinned_by", "VARCHAR(16)"),
        ("pinned_reason", "TEXT"),
    ):
        if col not in cols:
            await conn.execute(
                text(f"ALTER TABLE user_exercise_state ADD COLUMN {col} {ddl}")
            )

    result = await conn.execute(text("PRAGMA table_info(users)"))
    cols = {row[1] for row in result}
    if "is_program_admin" not in cols:
        await conn.execute(
            text("ALTER TABLE users ADD COLUMN is_program_admin BOOLEAN DEFAULT 0")
        )
    if "log_level" not in cols:
        await conn.execute(
            text("ALTER TABLE users ADD COLUMN log_level VARCHAR(16) DEFAULT 'minimal'")
        )
    if "sex" not in cols:
        await conn.execute(text("ALTER TABLE users ADD COLUMN sex VARCHAR(16)"))
    if "age" not in cols:
        await conn.execute(text("ALTER TABLE users ADD COLUMN age INTEGER"))
    if "height_cm" not in cols:
        await conn.execute(text("ALTER TABLE users ADD COLUMN height_cm FLOAT"))
    if "experience_as_of" not in cols:
        await conn.execute(
            text("ALTER TABLE users ADD COLUMN experience_as_of DATETIME")
        )
        # Backfill: grow from account creation for users who already set stazh
        await conn.execute(
            text(
                "UPDATE users SET experience_as_of = created_at "
                "WHERE experience_months IS NOT NULL AND experience_as_of IS NULL"
            )
        )
    if "ai_session_enabled" not in cols:
        await conn.execute(
            text("ALTER TABLE users ADD COLUMN ai_session_enabled BOOLEAN DEFAULT 1")
        )
    if "ai_week_enabled" not in cols:
        await conn.execute(
            text("ALTER TABLE users ADD COLUMN ai_week_enabled BOOLEAN DEFAULT 1")
        )
    else:
        # Column existed with old DEFAULT 0 — bump SQLite default is a no-op; backfill below
        pass
    if "ai_dest" not in cols:
        await conn.execute(
            text("ALTER TABLE users ADD COLUMN ai_dest VARCHAR(16) DEFAULT 'both'")
        )
    if "persona_slug" not in cols:
        await conn.execute(
            text("ALTER TABLE users ADD COLUMN persona_slug VARCHAR(64)")
        )
    if "ai_quota_month" not in cols:
        await conn.execute(
            text("ALTER TABLE users ADD COLUMN ai_quota_month INTEGER")
        )
    if "ai_quota_pack" not in cols:
        await conn.execute(
            text("ALTER TABLE users ADD COLUMN ai_quota_pack INTEGER DEFAULT 0")
        )
    # One-shot backfill to new product defaults (flag in app_settings)
    flag = await conn.execute(
        text("SELECT value FROM app_settings WHERE key = 'ai_prefs_default_both_v1'")
    )
    if flag.fetchone() is None:
        await conn.execute(
            text(
                "UPDATE users SET ai_session_enabled = 1, ai_week_enabled = 1, ai_dest = 'both'"
            )
        )
        await conn.execute(
            text(
                "INSERT OR REPLACE INTO app_settings (key, value) "
                "VALUES ('ai_prefs_default_both_v1', '1')"
            )
        )

    result = await conn.execute(text("PRAGMA table_info(group_chat)"))
    gcols = {row[1] for row in result}
    if gcols and "week_digest_hour" not in gcols:
        await conn.execute(
            text("ALTER TABLE group_chat ADD COLUMN week_digest_hour INTEGER DEFAULT 20")
        )
    if gcols and "week_digest_weekday" not in gcols:
        await conn.execute(
            text("ALTER TABLE group_chat ADD COLUMN week_digest_weekday INTEGER DEFAULT 6")
        )
    if gcols and "persona_slug" not in gcols:
        await conn.execute(
            text("ALTER TABLE group_chat ADD COLUMN persona_slug VARCHAR(64)")
        )
    if gcols and "morning_reminder_enabled" not in gcols:
        await conn.execute(
            text(
                "ALTER TABLE group_chat ADD COLUMN morning_reminder_enabled "
                "BOOLEAN DEFAULT 0"
            )
        )
    if gcols and "missing_nudge_enabled" not in gcols:
        await conn.execute(
            text(
                "ALTER TABLE group_chat ADD COLUMN missing_nudge_enabled "
                "BOOLEAN DEFAULT 1"
            )
        )
    if gcols and "missing_nudge_hour" not in gcols:
        await conn.execute(
            text(
                "ALTER TABLE group_chat ADD COLUMN missing_nudge_hour "
                "INTEGER DEFAULT 16"
            )
        )

    result = await conn.execute(text("PRAGMA table_info(sessions)"))
    cols = {row[1] for row in result}
    if "energy_1_5" not in cols:
        await conn.execute(text("ALTER TABLE sessions ADD COLUMN energy_1_5 INTEGER"))
    if "sleep_1_5" not in cols:
        await conn.execute(text("ALTER TABLE sessions ADD COLUMN sleep_1_5 INTEGER"))
    if "pain_1_5" not in cols:
        await conn.execute(text("ALTER TABLE sessions ADD COLUMN pain_1_5 INTEGER"))
    if "replacements_json" not in cols:
        await conn.execute(text("ALTER TABLE sessions ADD COLUMN replacements_json TEXT"))

    result = await conn.execute(text("PRAGMA table_info(session_sets)"))
    cols = {row[1] for row in result}
    if "rpe_1_10" not in cols:
        await conn.execute(text("ALTER TABLE session_sets ADD COLUMN rpe_1_10 INTEGER"))
    if "planned_kg" not in cols:
        await conn.execute(text("ALTER TABLE session_sets ADD COLUMN planned_kg FLOAT"))
    if "planned_reps" not in cols:
        await conn.execute(text("ALTER TABLE session_sets ADD COLUMN planned_reps INTEGER"))
    if "planned_rpe" not in cols:
        await conn.execute(text("ALTER TABLE session_sets ADD COLUMN planned_rpe INTEGER"))
    if "plan_source" not in cols:
        await conn.execute(
            text("ALTER TABLE session_sets ADD COLUMN plan_source VARCHAR(16)")
        )

    # Strength standards: ensure t6..t10 exist (migration 5 → 10 levels)
    result = await conn.execute(text("PRAGMA table_info(exercise_strength_standard)"))
    std_cols = {row[1] for row in result}
    if std_cols:
        for col in (
            "male_t6",
            "male_t7",
            "male_t8",
            "male_t9",
            "male_t10",
            "female_t6",
            "female_t7",
            "female_t8",
            "female_t9",
            "female_t10",
        ):
            if col not in std_cols:
                await conn.execute(
                    text(f"ALTER TABLE exercise_strength_standard ADD COLUMN {col} FLOAT")
                )

    result = await conn.execute(text("PRAGMA table_info(coach_usage_logs)"))
    usage_cols = {row[1] for row in result}
    if usage_cols and "provider" not in usage_cols:
        await conn.execute(
            text("ALTER TABLE coach_usage_logs ADD COLUMN provider VARCHAR(32)")
        )
    if usage_cols and "quota_cost" not in usage_cols:
        await conn.execute(
            text("ALTER TABLE coach_usage_logs ADD COLUMN quota_cost INTEGER DEFAULT 0")
        )
    if usage_cols and "request_text" not in usage_cols:
        await conn.execute(
            text("ALTER TABLE coach_usage_logs ADD COLUMN request_text TEXT")
        )
    if usage_cols and "response_text" not in usage_cols:
        await conn.execute(
            text("ALTER TABLE coach_usage_logs ADD COLUMN response_text TEXT")
        )
    if usage_cols and "crew_id" not in usage_cols:
        await conn.execute(
            text("ALTER TABLE coach_usage_logs ADD COLUMN crew_id INTEGER")
        )
    await ensure_coach_usage_finish_reason(conn, usage_cols)

    result = await conn.execute(text("PRAGMA table_info(crews)"))
    crew_cols = {row[1] for row in result}
    if crew_cols and "ai_quota_month" not in crew_cols:
        await conn.execute(
            text("ALTER TABLE crews ADD COLUMN ai_quota_month INTEGER")
        )
    if crew_cols and "ai_quota_pack" not in crew_cols:
        await conn.execute(
            text("ALTER TABLE crews ADD COLUMN ai_quota_pack INTEGER DEFAULT 0")
        )
    if crew_cols and "persona_slug" not in crew_cols:
        await conn.execute(
            text("ALTER TABLE crews ADD COLUMN persona_slug VARCHAR(64)")
        )

    await _migrate_schedule_mode(conn)

    result = await conn.execute(text("PRAGMA table_info(agent_drafts)"))
    ad_cols = {row[1] for row in result}
    if ad_cols and "seed_json" not in ad_cols:
        await conn.execute(text("ALTER TABLE agent_drafts ADD COLUMN seed_json TEXT"))

    result = await conn.execute(text("PRAGMA table_info(agent_runs)"))
    ar_cols = {row[1] for row in result}
    if ar_cols and "ctx_chars" not in ar_cols:
        await conn.execute(text("ALTER TABLE agent_runs ADD COLUMN ctx_chars INTEGER"))
    if ar_cols and "elapsed_ms" not in ar_cols:
        await conn.execute(text("ALTER TABLE agent_runs ADD COLUMN elapsed_ms INTEGER"))
    await ensure_agent_feedback_schema(conn)

    result = await conn.execute(text("PRAGMA table_info(program_proposal_votes)"))
    pv_cols = {row[1] for row in result}
    if pv_cols and "stale" not in pv_cols:
        await conn.execute(
            text(
                "ALTER TABLE program_proposal_votes "
                "ADD COLUMN stale BOOLEAN DEFAULT 0"
            )
        )

    from app.services.agent.live import ensure_agent_paused_runs

    await ensure_agent_paused_runs(conn)
    await _migrate_crews(conn)
    await migrate_program_draft_tables(conn)


async def ensure_agent_feedback_schema(conn) -> None:
    """Idempotent: token columns on agent_runs + agent_run_feedback table.

    ``create_all`` builds the table on a fresh DB. This covers databases that
    already had ``agent_runs`` before the feedback columns existed.
    """
    result = await conn.execute(text("PRAGMA table_info(agent_runs)"))
    ar_cols = {row[1] for row in result}
    if ar_cols and "prompt_tokens" not in ar_cols:
        await conn.execute(
            text("ALTER TABLE agent_runs ADD COLUMN prompt_tokens INTEGER DEFAULT 0")
        )
    if ar_cols and "output_tokens" not in ar_cols:
        await conn.execute(
            text("ALTER TABLE agent_runs ADD COLUMN output_tokens INTEGER DEFAULT 0")
        )
    if ar_cols and "finish_reason" not in ar_cols:
        await conn.execute(
            text("ALTER TABLE agent_runs ADD COLUMN finish_reason VARCHAR(32)")
        )

    await conn.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS agent_run_feedback (
                id INTEGER PRIMARY KEY,
                agent_run_id INTEGER NOT NULL
                    REFERENCES agent_runs(id) ON DELETE CASCADE,
                kind VARCHAR(24) NOT NULL,
                severity VARCHAR(8) NOT NULL DEFAULT 'low',
                tool_name VARCHAR(64),
                title VARCHAR(200) NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                detail_json TEXT,
                dedupe_key VARCHAR(64) NOT NULL,
                source VARCHAR(24) NOT NULL DEFAULT 'friction',
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )
    for index_sql in (
        "CREATE INDEX IF NOT EXISTS ix_agent_run_feedback_agent_run_id "
        "ON agent_run_feedback (agent_run_id)",
        "CREATE INDEX IF NOT EXISTS ix_agent_run_feedback_kind "
        "ON agent_run_feedback (kind)",
        "CREATE INDEX IF NOT EXISTS ix_agent_run_feedback_severity "
        "ON agent_run_feedback (severity)",
        "CREATE INDEX IF NOT EXISTS ix_agent_run_feedback_dedupe_key "
        "ON agent_run_feedback (dedupe_key)",
        "CREATE INDEX IF NOT EXISTS ix_agent_run_feedback_created_at "
        "ON agent_run_feedback (created_at)",
    ):
        await conn.execute(text(index_sql))


async def _migrate_schedule_mode(conn) -> None:
    """Idempotent: rotation schedule columns on crews and templates.

    Existing rows keep schedule_mode='weekdays' via the column default.
    """
    result = await conn.execute(text("PRAGMA table_info(crews)"))
    crew_cols = {row[1] for row in result}
    if crew_cols and "schedule_mode" not in crew_cols:
        await conn.execute(
            text(
                "ALTER TABLE crews ADD COLUMN schedule_mode "
                "VARCHAR(16) DEFAULT 'weekdays'"
            )
        )
    if crew_cols and "reminder_weekdays" not in crew_cols:
        await conn.execute(
            text("ALTER TABLE crews ADD COLUMN reminder_weekdays VARCHAR(32)")
        )

    result = await conn.execute(text("PRAGMA table_info(templates)"))
    tpl_cols = {row[1] for row in result}
    if tpl_cols and "rotation_position" not in tpl_cols:
        await conn.execute(
            text("ALTER TABLE templates ADD COLUMN rotation_position INTEGER")
        )


async def _migrate_crews(conn) -> None:
    """Create crew tables, backfill default crew, add crew_id columns."""
    # Tables created via metadata.create_all; ensure columns on existing tables.
    result = await conn.execute(text("PRAGMA table_info(users)"))
    user_cols = {row[1] for row in result}
    if user_cols and "active_crew_id" not in user_cols:
        await conn.execute(
            text("ALTER TABLE users ADD COLUMN active_crew_id INTEGER REFERENCES crews(id)")
        )

    result = await conn.execute(text("PRAGMA table_info(crew_members)"))
    cm_cols = {row[1] for row in result}
    if cm_cols and "manual" not in cm_cols:
        await conn.execute(
            text("ALTER TABLE crew_members ADD COLUMN manual BOOLEAN DEFAULT 0")
        )

    result = await conn.execute(text("PRAGMA table_info(templates)"))
    tpl_cols = {row[1] for row in result}
    if tpl_cols and "crew_id" not in tpl_cols:
        await conn.execute(
            text("ALTER TABLE templates ADD COLUMN crew_id INTEGER REFERENCES crews(id)")
        )

    result = await conn.execute(text("PRAGMA table_info(program_change_logs)"))
    pcl_cols = {row[1] for row in result}
    if pcl_cols and "crew_id" not in pcl_cols:
        await conn.execute(
            text(
                "ALTER TABLE program_change_logs ADD COLUMN crew_id "
                "INTEGER REFERENCES crews(id)"
            )
        )

    result = await conn.execute(text("PRAGMA table_info(tennis_matches)"))
    tm_cols = {row[1] for row in result}
    if tm_cols and "crew_id" not in tm_cols:
        await conn.execute(
            text(
                "ALTER TABLE tennis_matches ADD COLUMN crew_id "
                "INTEGER REFERENCES crews(id)"
            )
        )

    # Rebuild schedule if still on old unique(weekday) without crew_id
    result = await conn.execute(text("PRAGMA table_info(schedule)"))
    sched_cols = {row[1] for row in result}
    if sched_cols and "crew_id" not in sched_cols:
        await conn.execute(
            text(
                """
                CREATE TABLE schedule_crew_mig (
                    id INTEGER PRIMARY KEY,
                    crew_id INTEGER REFERENCES crews(id),
                    weekday INTEGER NOT NULL,
                    template_id INTEGER NOT NULL REFERENCES templates(id) ON DELETE CASCADE,
                    UNIQUE (crew_id, weekday)
                )
                """
            )
        )
        await conn.execute(
            text(
                "INSERT INTO schedule_crew_mig (id, crew_id, weekday, template_id) "
                "SELECT id, NULL, weekday, template_id FROM schedule"
            )
        )
        await conn.execute(text("DROP TABLE schedule"))
        await conn.execute(text("ALTER TABLE schedule_crew_mig RENAME TO schedule"))

    # Repair orphan changelog rows left without crew_id (e.g. older code paths)
    result = await conn.execute(text("PRAGMA table_info(program_change_logs)"))
    pcl_cols = {row[1] for row in result.fetchall()}
    if "crew_id" in pcl_cols:
        await conn.execute(
            text(
                """
                UPDATE program_change_logs
                SET crew_id = (
                    SELECT t.crew_id FROM templates t
                    WHERE t.id = program_change_logs.template_id
                )
                WHERE crew_id IS NULL
                  AND template_id IS NOT NULL
                  AND EXISTS (
                    SELECT 1 FROM templates t
                    WHERE t.id = program_change_logs.template_id
                      AND t.crew_id IS NOT NULL
                  )
                """
            )
        )

    # Article queue: one-shot scheduled_on date
    art_tbl = await conn.execute(
        text(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name='article_topics'"
        )
    )
    if art_tbl.fetchone() is not None:
        art_cols = {
            row[1]
            for row in (
                await conn.execute(text("PRAGMA table_info(article_topics)"))
            ).fetchall()
        }
        if "scheduled_on" not in art_cols:
            await conn.execute(
                text("ALTER TABLE article_topics ADD COLUMN scheduled_on DATE")
            )

    # One-shot seed default crew + assign existing rows
    flag = await conn.execute(
        text("SELECT value FROM app_settings WHERE key = 'crew_default_v1'")
    )
    if flag.fetchone() is not None:
        return

    # Ensure crews table exists (create_all should have done it)
    crews_exist = await conn.execute(
        text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='crews'"
        )
    )
    if crews_exist.fetchone() is None:
        return

    existing = await conn.execute(text("SELECT id FROM crews LIMIT 1"))
    row = existing.fetchone()
    if row is None:
        await conn.execute(
            text(
                "INSERT INTO crews (name, kind) VALUES ('Основная', 'group')"
            )
        )
        crew_id = (await conn.execute(text("SELECT last_insert_rowid()"))).scalar()
    else:
        crew_id = row[0]

    await conn.execute(
        text("UPDATE templates SET crew_id = :cid WHERE crew_id IS NULL"),
        {"cid": crew_id},
    )
    await conn.execute(
        text("UPDATE schedule SET crew_id = :cid WHERE crew_id IS NULL"),
        {"cid": crew_id},
    )
    await conn.execute(
        text("UPDATE users SET active_crew_id = :cid WHERE active_crew_id IS NULL"),
        {"cid": crew_id},
    )
    await conn.execute(
        text(
            "UPDATE program_change_logs SET crew_id = :cid WHERE crew_id IS NULL"
        ),
        {"cid": crew_id},
    )
    await conn.execute(
        text("UPDATE tennis_matches SET crew_id = :cid WHERE crew_id IS NULL"),
        {"cid": crew_id},
    )

    # Membership for all users
    users = (await conn.execute(text("SELECT id FROM users"))).fetchall()
    for (uid,) in users:
        await conn.execute(
            text(
                "INSERT OR IGNORE INTO crew_members (crew_id, user_id) "
                "VALUES (:cid, :uid)"
            ),
            {"cid": crew_id, "uid": uid},
        )

    # Link existing group chats to default crew
    groups = (await conn.execute(text("SELECT id FROM group_chat"))).fetchall()
    for (gid,) in groups:
        await conn.execute(
            text(
                "INSERT OR IGNORE INTO crew_chats (crew_id, group_chat_id) "
                "VALUES (:cid, :gid)"
            ),
            {"cid": crew_id, "gid": gid},
        )

    await conn.execute(
        text(
            "INSERT OR REPLACE INTO app_settings (key, value) "
            "VALUES ('crew_default_v1', '1')"
        )
    )


async def _table_columns(conn, table: str) -> set[str] | None:
    """Column names, or None when the table does not exist."""
    found = (
        await conn.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name=:name"),
            {"name": table},
        )
    ).first()
    if not found:
        return None
    rows = (await conn.execute(text(f"PRAGMA table_info({table})"))).fetchall()
    return {row[1] for row in rows}


async def _ensure_columns(conn, table: str, columns: list[tuple[str, str]]) -> None:
    current = await _table_columns(conn, table)
    if current is None:
        return
    for name, ddl in columns:
        if name not in current:
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}"))


async def migrate_program_draft_tables(conn) -> None:
    """Idempotent startup migration for named program drafts and choice votes.

    create_all already builds these tables on a fresh database. This path also
    creates them if an older file skipped them, and adds any column that a
    later revision expects. Safe to run on every boot.
    """
    await conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS program_drafts ("
            "id INTEGER PRIMARY KEY, "
            "crew_id INTEGER REFERENCES crews(id) ON DELETE CASCADE, "
            "author_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL, "
            "name VARCHAR(128) DEFAULT '', "
            "source VARCHAR(16) DEFAULT 'manual', "
            "status VARCHAR(16) DEFAULT 'open', "
            "draft_json TEXT DEFAULT '{}', "
            "created_at DATETIME, "
            "updated_at DATETIME"
            ")"
        )
    )
    await _ensure_columns(
        conn,
        "program_drafts",
        [
            ("crew_id", "INTEGER"),
            ("author_user_id", "INTEGER"),
            ("name", "VARCHAR(128) DEFAULT ''"),
            ("source", "VARCHAR(16) DEFAULT 'manual'"),
            ("status", "VARCHAR(16) DEFAULT 'open'"),
            ("draft_json", "TEXT DEFAULT '{}'"),
            ("version", "INTEGER DEFAULT 1"),
            ("chat_id", "BIGINT"),
            ("message_id", "INTEGER"),
            ("base_json", "TEXT"),
            ("created_at", "DATETIME"),
            ("updated_at", "DATETIME"),
        ],
    )
    await conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS program_choice_votes ("
            "id INTEGER PRIMARY KEY, "
            "crew_id INTEGER REFERENCES crews(id) ON DELETE CASCADE, "
            "author_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL, "
            "status VARCHAR(16) DEFAULT 'open', "
            "options_json TEXT DEFAULT '[]', "
            "voter_ids_json TEXT, "
            "group_chat_id BIGINT, "
            "group_message_id INTEGER, "
            "deadline_at DATETIME, "
            "winner_key VARCHAR(32), "
            "created_at DATETIME, "
            "updated_at DATETIME, "
            "closed_at DATETIME"
            ")"
        )
    )
    await _ensure_columns(
        conn,
        "program_choice_votes",
        [
            ("crew_id", "INTEGER"),
            ("author_user_id", "INTEGER"),
            ("status", "VARCHAR(16) DEFAULT 'open'"),
            ("options_json", "TEXT DEFAULT '[]'"),
            ("voter_ids_json", "TEXT"),
            ("group_chat_id", "BIGINT"),
            ("group_message_id", "INTEGER"),
            ("deadline_at", "DATETIME"),
            ("winner_key", "VARCHAR(32)"),
            ("created_at", "DATETIME"),
            ("updated_at", "DATETIME"),
            ("closed_at", "DATETIME"),
        ],
    )
    await conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS program_choice_ballots ("
            "id INTEGER PRIMARY KEY, "
            "vote_id INTEGER REFERENCES program_choice_votes(id) ON DELETE CASCADE, "
            "user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, "
            "option_key VARCHAR(32), "
            "created_at DATETIME"
            ")"
        )
    )
    await _ensure_columns(
        conn,
        "program_choice_ballots",
        [
            ("vote_id", "INTEGER"),
            ("user_id", "INTEGER"),
            ("option_key", "VARCHAR(32)"),
            ("created_at", "DATETIME"),
        ],
    )
    for ddl in (
        "CREATE INDEX IF NOT EXISTS ix_program_drafts_crew_id ON program_drafts(crew_id)",
        "CREATE INDEX IF NOT EXISTS ix_program_drafts_author_user_id ON program_drafts(author_user_id)",
        "CREATE INDEX IF NOT EXISTS ix_program_drafts_source ON program_drafts(source)",
        "CREATE INDEX IF NOT EXISTS ix_program_drafts_status ON program_drafts(status)",
        "CREATE INDEX IF NOT EXISTS ix_program_drafts_created_at ON program_drafts(created_at)",
        "CREATE INDEX IF NOT EXISTS ix_program_choice_votes_crew_id ON program_choice_votes(crew_id)",
        "CREATE INDEX IF NOT EXISTS ix_program_choice_votes_author_user_id ON program_choice_votes(author_user_id)",
        "CREATE INDEX IF NOT EXISTS ix_program_choice_votes_status ON program_choice_votes(status)",
        "CREATE INDEX IF NOT EXISTS ix_program_choice_votes_created_at ON program_choice_votes(created_at)",
        "CREATE INDEX IF NOT EXISTS ix_program_choice_ballots_vote_id ON program_choice_ballots(vote_id)",
        "CREATE INDEX IF NOT EXISTS ix_program_choice_ballots_user_id ON program_choice_ballots(user_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_program_choice_ballot ON program_choice_ballots(vote_id, user_id)",
    ):
        await conn.execute(text(ddl))

    await conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS program_draft_revisions ("
            "id INTEGER PRIMARY KEY, "
            "draft_id INTEGER REFERENCES program_drafts(id) ON DELETE CASCADE, "
            "version INTEGER DEFAULT 1, "
            "draft_json TEXT DEFAULT '{}', "
            "actor_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL, "
            "summary TEXT DEFAULT '', "
            "touched_json TEXT DEFAULT '[]', "
            "conflict_note TEXT, "
            "created_at DATETIME"
            ")"
        )
    )
    await _ensure_columns(
        conn,
        "program_draft_revisions",
        [
            ("draft_id", "INTEGER"),
            ("version", "INTEGER DEFAULT 1"),
            ("draft_json", "TEXT DEFAULT '{}'"),
            ("actor_user_id", "INTEGER"),
            ("summary", "TEXT DEFAULT ''"),
            ("touched_json", "TEXT DEFAULT '[]'"),
            ("conflict_note", "TEXT"),
            ("created_at", "DATETIME"),
        ],
    )
    await conn.execute(
        text(
            "CREATE TABLE IF NOT EXISTS program_draft_sessions ("
            "id INTEGER PRIMARY KEY, "
            "draft_id INTEGER REFERENCES program_drafts(id) ON DELETE CASCADE, "
            "chat_id BIGINT, "
            "started_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL, "
            "root_message_id INTEGER, "
            "thread_ids_json TEXT DEFAULT '[]', "
            "expires_at DATETIME, "
            "awaiting BOOLEAN DEFAULT 0, "
            "active BOOLEAN DEFAULT 1, "
            "updated_at DATETIME"
            ")"
        )
    )
    await _ensure_columns(
        conn,
        "program_draft_sessions",
        [
            ("draft_id", "INTEGER"),
            ("chat_id", "BIGINT"),
            ("started_by_user_id", "INTEGER"),
            ("root_message_id", "INTEGER"),
            ("thread_ids_json", "TEXT DEFAULT '[]'"),
            ("expires_at", "DATETIME"),
            ("awaiting", "BOOLEAN DEFAULT 0"),
            ("active", "BOOLEAN DEFAULT 1"),
            ("updated_at", "DATETIME"),
        ],
    )
    for ddl in (
        "CREATE INDEX IF NOT EXISTS ix_program_draft_revisions_draft_id ON program_draft_revisions(draft_id)",
        "CREATE INDEX IF NOT EXISTS ix_program_draft_revisions_actor_user_id ON program_draft_revisions(actor_user_id)",
        "CREATE INDEX IF NOT EXISTS ix_program_draft_revisions_created_at ON program_draft_revisions(created_at)",
        "CREATE INDEX IF NOT EXISTS ix_program_draft_sessions_draft_id ON program_draft_sessions(draft_id)",
        "CREATE INDEX IF NOT EXISTS ix_program_draft_sessions_chat_id ON program_draft_sessions(chat_id)",
        "CREATE INDEX IF NOT EXISTS ix_program_draft_sessions_expires_at ON program_draft_sessions(expires_at)",
        "CREATE INDEX IF NOT EXISTS ix_program_drafts_chat_id ON program_drafts(chat_id)",
    ):
        await conn.execute(text(ddl))
    # Flag marks that this boot has the chat-edit columns. Column adds above
    # still run every time and only alter missing fields, so a second boot is a no-op.
    settings = await conn.execute(
        text(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='app_settings'"
        )
    )
    if settings.first() is not None:
        await conn.execute(
            text(
                "INSERT INTO app_settings (key, value) "
                "SELECT 'program_draft_edit_v1', '1' "
                "WHERE NOT EXISTS ("
                "SELECT 1 FROM app_settings WHERE key = 'program_draft_edit_v1'"
                ")"
            )
        )


async def get_session() -> AsyncGenerator[AsyncSession, None]:
    async with SessionLocal() as session:
        yield session
