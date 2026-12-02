from __future__ import annotations

import enum
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class TrainingPhase(str, enum.Enum):
    honeymoon = "honeymoon"
    intermediate = "intermediate"
    plateau = "plateau"


class Difficulty(str, enum.Enum):
    easy = "easy"
    normal = "normal"
    hard = "hard"
    failure = "failure"


class SessionStatus(str, enum.Enum):
    active = "active"
    finished = "finished"
    skipped = "skipped"


class TennisMatchStatus(str, enum.Enum):
    active = "active"
    finished = "finished"
    cancelled = "cancelled"


class LogLevel(str, enum.Enum):
    minimal = "minimal"
    standard = "standard"
    detailed = "detailed"


class CrewKind(str, enum.Enum):
    group = "group"
    solo = "solo"


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, unique=True, index=True)
    display_name: Mapped[str] = mapped_column(String(64))
    short_code: Mapped[str] = mapped_column(String(8))
    age: Mapped[int | None] = mapped_column(Integer, nullable=True)
    body_weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    height_cm: Mapped[float | None] = mapped_column(Float, nullable=True)
    experience_months: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # When experience_months was last set; effective stazh grows from this date.
    experience_as_of: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    phase: Mapped[TrainingPhase] = mapped_column(
        Enum(TrainingPhase),
        default=TrainingPhase.honeymoon,
    )
    log_level: Mapped[LogLevel] = mapped_column(
        Enum(LogLevel),
        default=LogLevel.minimal,
    )
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_program_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    sex: Mapped[str | None] = mapped_column(String(16), nullable=True)  # male | female
    onboarding_done: Mapped[bool] = mapped_column(Boolean, default=False)
    # AI digest prefs: session after workout / weekly; dest dm|group|both
    ai_session_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    ai_week_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    ai_dest: Mapped[str] = mapped_column(String(16), default="both")  # dm | group | both
    # Coach persona slug (bot_personas.slug); None → global default / female default
    persona_slug: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # AI quota: monthly limit override (NULL = AppSetting default solo); pack survives months
    ai_quota_month: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ai_quota_pack: Mapped[int] = mapped_column(Integer, default=0)
    active_crew_id: Mapped[int | None] = mapped_column(
        ForeignKey("crews.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    exercise_states: Mapped[list[UserExerciseState]] = relationship(back_populates="user")
    sessions: Mapped[list[WorkoutSession]] = relationship(back_populates="user")
    body_weight_logs: Mapped[list[BodyWeightLog]] = relationship(back_populates="user")
    note_logs: Mapped[list[ExerciseNoteLog]] = relationship(back_populates="user")
    nn_dialog_messages: Mapped[list["NnDialogMessage"]] = relationship(back_populates="user")
    nn_coach_memories: Mapped[list["NnCoachMemory"]] = relationship(back_populates="user")
    active_crew: Mapped["Crew | None"] = relationship(foreign_keys=[active_crew_id])


class PdConsent(Base):
    """Согласие на обработку ПДн (152-ФЗ). По telegram_id — пишется до создания users."""

    __tablename__ = "pd_consents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, index=True)
    version: Mapped[str] = mapped_column(String(16))
    accepted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="bot")


class Crew(Base):
    """One crew per GroupChat (kind=group) or one per solo athlete."""

    __tablename__ = "crews"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), default="Тусовка")
    kind: Mapped[CrewKind] = mapped_column(
        Enum(CrewKind), default=CrewKind.group, index=True
    )
    # AI quota for group crews only (solo uses user.ai_quota_*)
    ai_quota_month: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ai_quota_pack: Mapped[int] = mapped_column(Integer, default=0)
    # Coach persona for group digests / chat_group; None → global default
    persona_slug: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True
    )
    # weekdays = template per weekday (default). rotation = ordered days, per user.
    schedule_mode: Mapped[str] = mapped_column(
        String(16), default="weekdays", server_default="weekdays"
    )
    # Rotation only. NULL = remind every day; "" = no auto reminders; "0,2,4" = those weekdays.
    # Weekday programs ignore this. The rotation pointer itself is not stored here:
    # each member's next day is the one after their own last started/finished session.
    reminder_weekdays: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    members: Mapped[list["CrewMember"]] = relationship(
        back_populates="crew", cascade="all, delete-orphan"
    )
    chats: Mapped[list["CrewChat"]] = relationship(
        back_populates="crew", cascade="all, delete-orphan"
    )


class CrewChat(Base):
    __tablename__ = "crew_chats"
    __table_args__ = (UniqueConstraint("group_chat_id", name="uq_crew_chat_group"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    crew_id: Mapped[int] = mapped_column(
        ForeignKey("crews.id", ondelete="CASCADE"), index=True
    )
    group_chat_id: Mapped[int] = mapped_column(
        ForeignKey("group_chat.id", ondelete="CASCADE"), index=True
    )

    crew: Mapped[Crew] = relationship(back_populates="chats")
    group_chat: Mapped["GroupChat"] = relationship()


class CrewMember(Base):
    __tablename__ = "crew_members"
    __table_args__ = (UniqueConstraint("crew_id", "user_id", name="uq_crew_member"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    crew_id: Mapped[int] = mapped_column(
        ForeignKey("crews.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # Granted by admin: Telegram chat sync never removes it
    manual: Mapped[bool] = mapped_column(Boolean, default=False)

    crew: Mapped[Crew] = relationship(back_populates="members")
    user: Mapped[User] = relationship()


class GroupChat(Base):
    __tablename__ = "group_chat"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    reminder_hour: Mapped[int] = mapped_column(Integer, default=8)
    # Opt-in: morning group reminder is OFF by default
    morning_reminder_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    # Opt-in: midday DM nudge to athletes who have not logged yet
    missing_nudge_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    missing_nudge_hour: Mapped[int] = mapped_column(Integer, default=16)
    recap_hour: Mapped[int] = mapped_column(Integer, default=22)
    week_digest_hour: Mapped[int] = mapped_column(Integer, default=20)
    week_digest_weekday: Mapped[int] = mapped_column(Integer, default=6)  # 0=Mon .. 6=Sun
    # Coach persona for group digests / chat_group; None → global default
    persona_slug: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class WorkoutTemplate(Base):
    __tablename__ = "templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    crew_id: Mapped[int | None] = mapped_column(
        ForeignKey("crews.id", ondelete="CASCADE"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(128))
    hashtag: Mapped[str] = mapped_column(String(64))
    # Order in rotation mode (0-based). Ignored while the crew stays on weekdays.
    rotation_position: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    exercises: Mapped[list[TemplateExercise]] = relationship(
        back_populates="template",
        order_by="TemplateExercise.position",
        cascade="all, delete-orphan",
    )
    schedule_days: Mapped[list[ScheduleDay]] = relationship(back_populates="template")
    crew: Mapped[Crew | None] = relationship()


class TemplateExercise(Base):
    __tablename__ = "template_exercises"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    template_id: Mapped[int] = mapped_column(ForeignKey("templates.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(128))
    # Equipment / machine label for AI cues (e.g. «Hammer Strength», «канат»)
    machine_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # JSON list of muscle group keys (first = primary); see app.data.muscle_groups
    muscle_groups: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Shared key with partner in same template = one superset (A→B→rest)
    superset_pair_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # True = no external load; log reps only with weight=0
    bodyweight: Mapped[bool] = mapped_column(Boolean, default=False)
    # True = hold for time; log duration_sec, no weight and no reps
    timed: Mapped[bool] = mapped_column(Boolean, default=False)
    position: Mapped[int] = mapped_column(Integer, default=0)
    target_sets: Mapped[int] = mapped_column(Integer, default=3)
    target_reps_min: Mapped[int] = mapped_column(Integer, default=8)
    target_reps_max: Mapped[int] = mapped_column(Integer, default=12)
    weight_step: Mapped[float] = mapped_column(Float, default=2.5)

    template: Mapped[WorkoutTemplate] = relationship(back_populates="exercises")
    user_states: Mapped[list[UserExerciseState]] = relationship(back_populates="exercise")


class ScheduleDay(Base):
    __tablename__ = "schedule"
    __table_args__ = (
        UniqueConstraint("crew_id", "weekday", name="uq_schedule_crew_weekday"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    crew_id: Mapped[int | None] = mapped_column(
        ForeignKey("crews.id", ondelete="CASCADE"), nullable=True, index=True
    )
    weekday: Mapped[int] = mapped_column(Integer)  # 0=Mon .. 6=Sun
    template_id: Mapped[int] = mapped_column(ForeignKey("templates.id", ondelete="CASCADE"))

    template: Mapped[WorkoutTemplate] = relationship(back_populates="schedule_days")
    crew: Mapped[Crew | None] = relationship()


class ProgramChangeLog(Base):
    """Structural edits to a crew's program (exercises / schedule / templates)."""

    __tablename__ = "program_change_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    actor_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    crew_id: Mapped[int | None] = mapped_column(
        ForeignKey("crews.id", ondelete="SET NULL"), nullable=True, index=True
    )
    action: Mapped[str] = mapped_column(String(40), index=True)
    exercise_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    template_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    weekday: Mapped[int | None] = mapped_column(Integer, nullable=True)
    exercise_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    template_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)

    actor: Mapped[User | None] = relationship()
    crew: Mapped[Crew | None] = relationship()


class UserExerciseState(Base):
    __tablename__ = "user_exercise_state"
    __table_args__ = (
        UniqueConstraint("user_id", "exercise_id", name="uq_user_exercise"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    exercise_id: Mapped[int] = mapped_column(ForeignKey("template_exercises.id", ondelete="CASCADE"))
    working_weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    suggested_weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_reps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_sets: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_difficulty: Mapped[Difficulty | None] = mapped_column(Enum(Difficulty), nullable=True)
    hard_streak: Mapped[int] = mapped_column(Integer, default=0)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Calibrated working weight: set by the athlete or auto-adjusted; AI must respect it
    pinned_weight: Mapped[float | None] = mapped_column(Float, nullable=True)
    pinned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pinned_by: Mapped[str | None] = mapped_column(String(16), nullable=True)
    pinned_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )

    user: Mapped[User] = relationship(back_populates="exercise_states")
    exercise: Mapped[TemplateExercise] = relationship(back_populates="user_states")


class WorkoutSession(Base):
    __tablename__ = "sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    template_id: Mapped[int] = mapped_column(ForeignKey("templates.id", ondelete="SET NULL"), nullable=True)
    session_date: Mapped[date] = mapped_column(Date, index=True)
    status: Mapped[SessionStatus] = mapped_column(Enum(SessionStatus), default=SessionStatus.active)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Session-only exercise swaps: {"<template_exercise_id>": {"name": "...", "archive_id": N}}
    replacements_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    energy_1_5: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sleep_1_5: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pain_1_5: Mapped[int | None] = mapped_column(Integer, nullable=True)

    user: Mapped[User] = relationship(back_populates="sessions")
    template: Mapped[WorkoutTemplate | None] = relationship()
    sets: Mapped[list[SessionSet]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="SessionSet.id",
    )


class SessionSet(Base):
    __tablename__ = "session_sets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(ForeignKey("sessions.id", ondelete="CASCADE"))
    exercise_id: Mapped[int] = mapped_column(ForeignKey("template_exercises.id", ondelete="SET NULL"), nullable=True)
    exercise_name: Mapped[str] = mapped_column(String(128))
    reps: Mapped[int] = mapped_column(Integer)
    weight: Mapped[float] = mapped_column(Float)
    sets_count: Mapped[int] = mapped_column(Integer)
    difficulty: Mapped[Difficulty] = mapped_column(Enum(Difficulty))
    volume: Mapped[float] = mapped_column(Float)  # reps * weight * sets
    set_number: Mapped[int] = mapped_column(Integer, default=0)
    drop_index: Mapped[int] = mapped_column(Integer, default=0)
    rpe_1_10: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Set is a hold: seconds. reps/weight stay 0. NULL = ordinary weight×reps set.
    duration_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Athlete signaled this set done (log screen open, or Stop on a hold).
    set_finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # When the following set started. NULL until that set begins, and on old rows.
    next_set_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Rest before THIS set: its start − previous set_finished_at. NULL if unknown.
    rest_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # AI proposal stamped at log time (week_plan slot or live_set GF_NEXT)
    planned_kg: Mapped[float | None] = mapped_column(Float, nullable=True)
    planned_reps: Mapped[int | None] = mapped_column(Integer, nullable=True)
    planned_rpe: Mapped[int | None] = mapped_column(Integer, nullable=True)
    plan_source: Mapped[str | None] = mapped_column(String(16), nullable=True)  # week_plan | live
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    session: Mapped[WorkoutSession] = relationship(back_populates="sets")
    exercise: Mapped[TemplateExercise | None] = relationship()


class BodyWeightLog(Base):
    __tablename__ = "body_weight_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    weight: Mapped[float] = mapped_column(Float)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User] = relationship(back_populates="body_weight_logs")


class ExerciseNoteLog(Base):
    __tablename__ = "exercise_note_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    exercise_id: Mapped[int | None] = mapped_column(
        ForeignKey("template_exercises.id", ondelete="SET NULL"), nullable=True
    )
    exercise_name: Mapped[str] = mapped_column(String(128))
    session_id: Mapped[int | None] = mapped_column(
        ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True
    )
    text: Mapped[str | None] = mapped_column(Text, nullable=True)
    cleared: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User] = relationship(back_populates="note_logs")


class ExerciseArchive(Base):
    """Named exercises that survive removal from templates.

    owner_user_id IS NULL → shared catalog (superadmin).
    owner_user_id set → personal pool («Мои упражнения»).
    """

    __tablename__ = "exercise_archive"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    # Unique among shared (owner NULL) and among each owner's personal — see migrate.
    name_key: Mapped[str] = mapped_column(String(128), index=True)
    owner_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    # Canonical equipment label — shared by all TemplateExercise copies of this name
    machine_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # JSON list of muscle group keys (first = primary)
    muscle_groups: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Prototype for TemplateExercise.superset_pair_key when copying from archive
    superset_pair_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Prototype for TemplateExercise.bodyweight when copying from archive
    bodyweight: Mapped[bool] = mapped_column(Boolean, default=False)
    # Prototype for TemplateExercise.timed (hold measured in seconds)
    timed: Mapped[bool] = mapped_column(Boolean, default=False)
    target_sets: Mapped[int] = mapped_column(Integer, default=3)
    target_reps_min: Mapped[int] = mapped_column(Integer, default=8)
    target_reps_max: Mapped[int] = mapped_column(Integer, default=12)
    weight_step: Mapped[float] = mapped_column(Float, default=2.5)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class ExerciseStrengthStandard(Base):
    """Bodyweight (or reps) thresholds for 10 strength levels per exercise."""

    __tablename__ = "exercise_strength_standard"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128))
    name_key: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    mode: Mapped[str] = mapped_column(String(16), default="ratio")  # ratio | reps
    male_t1: Mapped[float] = mapped_column(Float, default=0.15)
    male_t2: Mapped[float] = mapped_column(Float, default=0.25)
    male_t3: Mapped[float] = mapped_column(Float, default=0.35)
    male_t4: Mapped[float] = mapped_column(Float, default=0.45)
    male_t5: Mapped[float] = mapped_column(Float, default=0.55)
    male_t6: Mapped[float] = mapped_column(Float, default=0.7)
    male_t7: Mapped[float] = mapped_column(Float, default=0.85)
    male_t8: Mapped[float] = mapped_column(Float, default=1.0)
    male_t9: Mapped[float] = mapped_column(Float, default=1.2)
    male_t10: Mapped[float] = mapped_column(Float, default=1.4)
    female_t1: Mapped[float] = mapped_column(Float, default=0.1)
    female_t2: Mapped[float] = mapped_column(Float, default=0.18)
    female_t3: Mapped[float] = mapped_column(Float, default=0.25)
    female_t4: Mapped[float] = mapped_column(Float, default=0.35)
    female_t5: Mapped[float] = mapped_column(Float, default=0.45)
    female_t6: Mapped[float] = mapped_column(Float, default=0.55)
    female_t7: Mapped[float] = mapped_column(Float, default=0.7)
    female_t8: Mapped[float] = mapped_column(Float, default=0.85)
    female_t9: Mapped[float] = mapped_column(Float, default=1.0)
    female_t10: Mapped[float] = mapped_column(Float, default=1.2)
    needs_review: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class RecapSent(Base):
    """Tracks whether morning reminder / evening recap was already sent for a date."""

    __tablename__ = "recap_sent"
    __table_args__ = (
        UniqueConstraint("chat_id", "recap_date", "kind", name="uq_recap_day_kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    recap_date: Mapped[date] = mapped_column(Date)
    kind: Mapped[str] = mapped_column(String(32))  # reminder | recap | ai_week_plan | …
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UserExerciseWeekPlan(Base):
    """AI-prescribed per-exercise set targets for a calendar week (Mon start)."""

    __tablename__ = "user_exercise_week_plans"
    __table_args__ = (
        UniqueConstraint(
            "user_id",
            "exercise_id",
            "week_start",
            name="uq_user_ex_week_plan",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    exercise_id: Mapped[int] = mapped_column(
        ForeignKey("template_exercises.id", ondelete="CASCADE"), index=True
    )
    week_start: Mapped[date] = mapped_column(Date, index=True)
    advice: Mapped[str | None] = mapped_column(Text, nullable=True)
    sets_json: Mapped[str] = mapped_column(Text, default="[]")
    usage_log_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    user: Mapped[User] = relationship()
    exercise: Mapped[TemplateExercise] = relationship()


class NnDialogMessage(Base):
    """Per-user LLM coach dialogue (one private thread; system prompt is not stored)."""

    __tablename__ = "nn_dialog_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    role: Mapped[str] = mapped_column(String(16))  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    user: Mapped[User] = relationship(back_populates="nn_dialog_messages")


class NnGroupDialogMessage(Base):
    """Shared group-thread with the bot (replies/@mentions from all members)."""

    __tablename__ = "nn_group_dialog_messages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    group_chat_id: Mapped[int] = mapped_column(
        ForeignKey("group_chat.id", ondelete="CASCADE"), index=True
    )
    author_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    role: Mapped[str] = mapped_column(String(16))  # user | assistant
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    author: Mapped[User | None] = relationship()


class NnCoachMemory(Base):
    """Long-term coach notes (ChatGPT-style memory), separate from dialog tail."""

    __tablename__ = "nn_coach_memories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    user: Mapped[User] = relationship(back_populates="nn_coach_memories")


class ArticleTopic(Base):
    """One-shot AI article queued for a single schedule slot day."""

    __tablename__ = "article_topics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    brief: Mapped[str] = mapped_column(Text, default="")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    # Legacy fields (global slot hour/weekdays live in app_settings now)
    hour: Mapped[int] = mapped_column(Integer, default=17)
    weekdays: Mapped[str] = mapped_column(String(32), default="1,3,5")
    # Calendar date (local) when this topic should be posted — once
    scheduled_on: Mapped[date | None] = mapped_column(Date, nullable=True, index=True)
    last_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    chats: Mapped[list["ArticleTopicChat"]] = relationship(
        back_populates="topic", cascade="all, delete-orphan"
    )
    users: Mapped[list["ArticleTopicUser"]] = relationship(
        back_populates="topic", cascade="all, delete-orphan"
    )


class ArticleTopicChat(Base):
    """Which GroupChat rows receive a given article topic."""

    __tablename__ = "article_topic_chats"
    __table_args__ = (
        UniqueConstraint("topic_id", "group_chat_id", name="uq_article_topic_chat"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    topic_id: Mapped[int] = mapped_column(
        ForeignKey("article_topics.id", ondelete="CASCADE"), index=True
    )
    group_chat_id: Mapped[int] = mapped_column(
        ForeignKey("group_chat.id", ondelete="CASCADE"), index=True
    )

    topic: Mapped[ArticleTopic] = relationship(back_populates="chats")
    group_chat: Mapped["GroupChat"] = relationship()


class ArticleTopicUser(Base):
    """Which users receive a topic in their personal Telegram DM."""

    __tablename__ = "article_topic_users"
    __table_args__ = (
        UniqueConstraint("topic_id", "user_id", name="uq_article_topic_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    topic_id: Mapped[int] = mapped_column(
        ForeignKey("article_topics.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )

    topic: Mapped[ArticleTopic] = relationship(back_populates="users")
    user: Mapped["User"] = relationship()


class CoachSoftAsk(Base):
    """One-shot soft CTA woven into personal coach replies (admin-managed)."""

    __tablename__ = "coach_soft_asks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(128))
    instruction: Mapped[str] = mapped_column(Text)
    # all | log_minimal | log_not_detailed
    audience: Mapped[str] = mapped_column(String(32), default="all")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    seen: Mapped[list["CoachSoftAskSeen"]] = relationship(
        back_populates="ask", cascade="all, delete-orphan"
    )


class CoachSoftAskSeen(Base):
    """User already received this soft-ask once — do not inject again."""

    __tablename__ = "coach_soft_ask_seen"
    __table_args__ = (
        UniqueConstraint("ask_id", "user_id", name="uq_soft_ask_seen_user"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ask_id: Mapped[int] = mapped_column(
        ForeignKey("coach_soft_asks.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reply_excerpt: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    ask: Mapped[CoachSoftAsk] = relationship(back_populates="seen")
    user: Mapped[User] = relationship()


class CoachUsageLog(Base):
    """Local LLM call accounting for admin quota display."""

    __tablename__ = "coach_usage_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    status: Mapped[str] = mapped_column(String(16))  # ok | error | 429
    provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # Group-kind attribution (session_group / week_group / chat_group / article)
    crew_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    user_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    duration_sec: Mapped[float] = mapped_column(Float, default=0.0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # Provider billing units (e.g. Tokenn remain_quota delta); 0 if unknown
    quota_cost: Mapped[int] = mapped_column(Integer, default=0)
    request_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    response_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    quota_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    quota_value: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Provider stop reason (stop, length, …). Null on rows written before the column.
    finish_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class UserActionLog(Base):
    """High-signal bot actions for admin per-user activity trail."""

    __tablename__ = "user_action_logs"
    __table_args__ = (Index("ix_user_action_logs_user_id_id", "user_id", "id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    action: Mapped[str] = mapped_column(String(48), index=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    entity_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    user: Mapped[User] = relationship()


class MachinePhotoSighting(Base):
    """Short-lived crew memory of recent photo recognitions (concurrent dedupe)."""

    __tablename__ = "machine_photo_sightings"
    __table_args__ = (
        Index("ix_machine_photo_sightings_crew_created", "crew_id", "created_at"),
        Index("ix_machine_photo_sightings_user_created", "user_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    crew_id: Mapped[int | None] = mapped_column(
        ForeignKey("crews.id", ondelete="CASCADE"), nullable=True, index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(128))
    name_key: Mapped[str] = mapped_column(String(128), index=True)
    machine_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    muscle_primary: Mapped[str | None] = mapped_column(String(64), nullable=True)
    draft_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    archive_id: Mapped[int | None] = mapped_column(
        ForeignKey("exercise_archive.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class BotPersona(Base):
    """Configurable coach personality (tone/style only — facts stay in CORE_RULES)."""

    __tablename__ = "bot_personas"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(128))
    style_text: Mapped[str] = mapped_column(Text, default="")
    is_builtin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
    )


class AppSetting(Base):
    """Simple key/value settings (e.g. active coach LLM provider)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")


class TennisMatch(Base):
    """1v1 tennis match among onboarded users (final score only)."""

    __tablename__ = "tennis_matches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    crew_id: Mapped[int | None] = mapped_column(
        ForeignKey("crews.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[TennisMatchStatus] = mapped_column(
        Enum(TennisMatchStatus),
        default=TennisMatchStatus.active,
        index=True,
    )
    player_a_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    player_b_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    score_a: Mapped[int] = mapped_column(Integer, default=0)
    score_b: Mapped[int] = mapped_column(Integer, default=0)
    winner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    finished_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    cancelled_by_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    player_a: Mapped[User] = relationship(foreign_keys=[player_a_id])
    player_b: Mapped[User] = relationship(foreign_keys=[player_b_id])
    winner: Mapped[User | None] = relationship(foreign_keys=[winner_id])
    created_by: Mapped[User | None] = relationship(foreign_keys=[created_by_id])
    finished_by: Mapped[User | None] = relationship(foreign_keys=[finished_by_id])
    cancelled_by: Mapped[User | None] = relationship(foreign_keys=[cancelled_by_id])


class ChatTailMessage(Base):
    """Recent private Telegram bubbles (bot + user) for spontaneous coach context."""

    __tablename__ = "chat_tail_messages"
    __table_args__ = (
        Index("ix_chat_tail_tg_id", "telegram_id", "id"),
        Index("ix_chat_tail_tg_msg", "telegram_id", "tg_message_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_id: Mapped[int] = mapped_column(BigInteger, index=True)
    role: Mapped[str] = mapped_column(String(8))  # user | bot
    content: Mapped[str] = mapped_column(Text)
    tg_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class CrewDayOverride(Base):
    """One-day schedule override for a crew (does not change weekly schedule)."""

    __tablename__ = "crew_day_overrides"
    __table_args__ = (
        UniqueConstraint("crew_id", "override_date", name="uq_crew_day_override"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    crew_id: Mapped[int] = mapped_column(
        ForeignKey("crews.id", ondelete="CASCADE"), index=True
    )
    override_date: Mapped[date] = mapped_column(Date, index=True)
    # NULL template_id = rest day
    template_id: Mapped[int | None] = mapped_column(
        ForeignKey("templates.id", ondelete="SET NULL"), nullable=True
    )
    created_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    crew: Mapped[Crew] = relationship()
    template: Mapped["WorkoutTemplate | None"] = relationship()


class AgentDraft(Base):
    """Per-user AI agent program draft (chat tools). One open draft per user."""

    __tablename__ = "agent_drafts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    # NULL → brand-new solo program (new_name used on apply)
    crew_id: Mapped[int | None] = mapped_column(
        ForeignKey("crews.id", ondelete="SET NULL"), nullable=True, index=True
    )
    new_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    draft_json: Mapped[str] = mapped_column(Text, default="{}")
    # Snapshot of live program at open time (for diff)
    base_json: Mapped[str] = mapped_column(Text, default="{}")
    # Starting draft at open (pending vote or live) — for rebase onto concurrent amends
    seed_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default="open", index=True
    )  # open | submitted | applied | discarded
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    user: Mapped[User] = relationship()
    crew: Mapped["Crew | None"] = relationship()


class ProgramProposal(Base):
    """Draft program change waiting for a unanimous crew vote."""

    __tablename__ = "program_proposals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    crew_id: Mapped[int] = mapped_column(
        ForeignKey("crews.id", ondelete="CASCADE"), index=True
    )
    author_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)
    draft_json: Mapped[str] = mapped_column(Text, default="{}")
    diff_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    blurb: Mapped[str | None] = mapped_column(Text, nullable=True)
    group_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    group_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    voter_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    crew: Mapped[Crew | None] = relationship()
    author: Mapped[User | None] = relationship()
    votes: Mapped[list["ProgramProposalVote"]] = relationship(
        back_populates="proposal", cascade="all, delete-orphan"
    )


class ProgramProposalVote(Base):
    __tablename__ = "program_proposal_votes"
    __table_args__ = (
        UniqueConstraint("proposal_id", "user_id", name="uq_proposal_vote"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    proposal_id: Mapped[int] = mapped_column(
        ForeignKey("program_proposals.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    vote: Mapped[str] = mapped_column(String(8))
    # True after package content changed — «Да» must be re-confirmed
    stale: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    proposal: Mapped[ProgramProposal] = relationship(back_populates="votes")
    user: Mapped[User] = relationship()


class AdminOpDraft(Base):
    """Staged admin-chat mutation: apply only after explicit confirm."""

    __tablename__ = "admin_op_drafts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    action: Mapped[str] = mapped_column(String(32), index=True)
    args_json: Mapped[str] = mapped_column(Text, default="{}")
    summary: Mapped[str] = mapped_column(String(400), default="")
    status: Mapped[str] = mapped_column(
        String(16), default="open", index=True
    )  # open | applied | discarded
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    admin: Mapped[User] = relationship()


class AgentQuickReply(Base):
    """Inline quick-reply buttons suggested after an agent message."""

    __tablename__ = "agent_quick_replies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    label: Mapped[str] = mapped_column(String(64))
    question: Mapped[str] = mapped_column(String(256))
    kind: Mapped[str] = mapped_column(String(16), default="chat")  # chat | chat_group
    group_chat_db_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    crew_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    user: Mapped[User] = relationship()


class AgentRun(Base):
    """One agent turn with tool-call trace for admin debugging."""

    __tablename__ = "agent_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    user_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kind: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    question: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="ok")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    submitted_draft_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actions_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    steps_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    final_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    ctx_chars: Mapped[int | None] = mapped_column(Integer, nullable=True)
    elapsed_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    finish_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    user: Mapped[User | None] = relationship()


class AgentRunFeedback(Base):
    """Developer-only note left by the coach about one agent run."""

    __tablename__ = "agent_run_feedback"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_run_id: Mapped[int] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[str] = mapped_column(String(24), index=True)
    severity: Mapped[str] = mapped_column(String(8), default="low", index=True)
    tool_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    detail_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(64), index=True)
    source: Mapped[str] = mapped_column(String(24), default="friction")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    run: Mapped[AgentRun] = relationship()


class AgentPausedRun(Base):
    """Agent loop paused on ask_user. Survives a process restart."""

    __tablename__ = "agent_paused_runs"
    __table_args__ = (
        Index(
            "ix_agent_paused_chat_user_status",
            "chat_id",
            "user_id",
            "status",
        ),
        Index("ix_agent_paused_expires", "status", "expires_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    message_thread_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    reply_to_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ask_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    group_chat_db_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    default_crew_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="waiting", index=True)
    question: Mapped[str | None] = mapped_column(Text, nullable=True)
    options_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    allow_text: Mapped[bool] = mapped_column(Boolean, default=True)
    source_question: Mapped[str | None] = mapped_column(Text, nullable=True)
    state_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    updates_sent: Mapped[int] = mapped_column(Integer, default=0)
    answer_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    answer_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    answered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    user: Mapped[User] = relationship()


class UserBugReport(Base):
    """User-submitted bug reports via report_bug agent tool."""

    __tablename__ = "user_bug_reports"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    kind: Mapped[str] = mapped_column(String(16), default="chat", index=True)
    crew_id: Mapped[int | None] = mapped_column(
        ForeignKey("crews.id", ondelete="SET NULL"), nullable=True, index=True
    )
    group_chat_db_id: Mapped[int | None] = mapped_column(
        ForeignKey("group_chat.id", ondelete="SET NULL"), nullable=True, index=True
    )
    title: Mapped[str] = mapped_column(String(120), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    context_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default="open", index=True
    )  # open | closed
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_by_admin_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    user: Mapped[User] = relationship(foreign_keys=[user_id])
    crew: Mapped["Crew | None"] = relationship()
    group_chat: Mapped["GroupChat | None"] = relationship()
    closed_by: Mapped[User | None] = relationship(foreign_keys=[closed_by_admin_id])


class BotErrorLog(Base):
    """Unhandled handler crashes for admin-chat debugging (not NN/agent)."""

    __tablename__ = "bot_error_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    exc_type: Mapped[str] = mapped_column(String(128), index=True)
    message: Mapped[str | None] = mapped_column(Text, nullable=True)
    traceback: Mapped[str | None] = mapped_column(Text, nullable=True)
    update_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    handler: Mapped[str | None] = mapped_column(String(128), nullable=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    telegram_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    callback_data: Mapped[str | None] = mapped_column(String(256), nullable=True)
    message_text: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    user: Mapped[User | None] = relationship()


class AdminOutboundMessage(Base):
    """Admin-initiated DM/group send for status + reply tracking."""

    __tablename__ = "admin_outbound_messages"
    __table_args__ = (
        Index("ix_admin_outbound_chat_msg", "chat_id", "tg_message_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    dest_kind: Mapped[str] = mapped_column(String(16))  # dm | group
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    group_chat_db_id: Mapped[int | None] = mapped_column(
        ForeignKey("group_chat.id", ondelete="SET NULL"), nullable=True, index=True
    )
    text: Mapped[str] = mapped_column(Text)
    tg_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), default="sent", index=True
    )  # sent | failed | blocked
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    replied_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reply_preview: Mapped[str | None] = mapped_column(String(280), nullable=True)

    admin: Mapped[User] = relationship(foreign_keys=[admin_user_id])
    user: Mapped[User | None] = relationship(foreign_keys=[user_id])
    group_chat: Mapped[GroupChat | None] = relationship()


class ProgramDraft(Base):
    """Named full-program variant. Does not change the live program until applied.

    status: open | applied | archived | deleted
    source: manual | coach | history
    """

    __tablename__ = "program_drafts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    crew_id: Mapped[int | None] = mapped_column(
        ForeignKey("crews.id", ondelete="CASCADE"), nullable=True, index=True
    )
    author_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(128), default="")
    source: Mapped[str] = mapped_column(String(16), default="manual", index=True)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    draft_json: Mapped[str] = mapped_column(Text, default="{}")
    # Monotonic revision. Undo appends a new version whose body is the previous one.
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    # Telegram chat where the review card was posted, and that message.
    chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True, index=True)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Live program at save time, so the card can show the diff («убрать / добавить»).
    base_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    crew: Mapped[Crew | None] = relationship()
    author: Mapped[User | None] = relationship()


class ProgramDraftRevision(Base):
    """One saved body of a named program draft. The row itself stays put."""

    __tablename__ = "program_draft_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[int] = mapped_column(
        ForeignKey("program_drafts.id", ondelete="CASCADE"), index=True
    )
    version: Mapped[int] = mapped_column(Integer, default=1)
    draft_json: Mapped[str] = mapped_column(Text, default="{}")
    actor_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    summary: Mapped[str] = mapped_column(Text, default="")
    touched_json: Mapped[str] = mapped_column(Text, default="[]")
    conflict_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )

    draft: Mapped[ProgramDraft] = relationship()
    actor: Mapped[User | None] = relationship()


class ProgramDraftSession(Base):
    """Short-lived thread in which follow-ups edit one named draft.

    TTL is refreshed on each accepted turn. A reply to any message id in
    ``thread_ids_json`` continues the session; other group chatter does not.
    """

    __tablename__ = "program_draft_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    draft_id: Mapped[int] = mapped_column(
        ForeignKey("program_drafts.id", ondelete="CASCADE"), index=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    started_by_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    root_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    thread_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    # DM: the next message in this chat continues the session without a reply-quote.
    awaiting: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    draft: Mapped[ProgramDraft] = relationship()


class ProgramChoiceVote(Base):
    """One-of-many vote: crew picks a program draft (or keeps the live program)."""

    __tablename__ = "program_choice_votes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    crew_id: Mapped[int] = mapped_column(
        ForeignKey("crews.id", ondelete="CASCADE"), index=True
    )
    author_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)
    # [{key, draft_id, label, draft_json}] — json is the snapshot at launch
    options_json: Mapped[str] = mapped_column(Text, default="[]")
    voter_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Telegram chat id (same meaning as ProgramProposal.group_chat_id)
    group_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    group_message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    deadline_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    winner_key: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    closed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    crew: Mapped[Crew | None] = relationship()
    author: Mapped[User | None] = relationship()
    ballots: Mapped[list["ProgramChoiceBallot"]] = relationship(
        back_populates="vote", cascade="all, delete-orphan"
    )


class ProgramChoiceBallot(Base):
    __tablename__ = "program_choice_ballots"
    __table_args__ = (
        UniqueConstraint("vote_id", "user_id", name="uq_program_choice_ballot"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    vote_id: Mapped[int] = mapped_column(
        ForeignKey("program_choice_votes.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    option_key: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    vote: Mapped[ProgramChoiceVote] = relationship(back_populates="ballots")
    user: Mapped[User] = relationship()
