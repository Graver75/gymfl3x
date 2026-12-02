from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ExerciseArchive, SessionSet, TemplateExercise, WorkoutTemplate


def name_key(name: str) -> str:
    return " ".join(name.strip().split()).lower()


def _norm_machine(machine_name: str | None) -> str | None:
    if machine_name is None:
        return None
    cleaned = " ".join(str(machine_name).strip().split())
    return cleaned[:128] or None


def _norm_pair_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = " ".join(str(raw).strip().split()).lower()
    return cleaned[:64] or None


def _owner_clause(owner_user_id: int | None):
    """Shared (NULL) or personal owner filter."""
    if owner_user_id is None:
        return ExerciseArchive.owner_user_id.is_(None)
    return ExerciseArchive.owner_user_id == owner_user_id


async def get_archive_item(
    session: AsyncSession,
    name: str,
    *,
    owner_user_id: int | None = None,
) -> ExerciseArchive | None:
    key = name_key(name)
    return (
        await session.execute(
            select(ExerciseArchive).where(
                ExerciseArchive.name_key == key,
                _owner_clause(owner_user_id),
            )
        )
    ).scalar_one_or_none()


async def upsert_archive(
    session: AsyncSession,
    name: str,
    *,
    owner_user_id: int | None = None,
    create_missing: bool = True,
    target_sets: int | None = None,
    target_reps_min: int | None = None,
    target_reps_max: int | None = None,
    weight_step: float | None = None,
    machine_name: str | None = None,
    muscle_groups: str | None = None,
    superset_pair_key: str | None = None,
    bodyweight: bool | None = None,
    timed: bool | None = None,
    overwrite_targets: bool = False,
    overwrite_machine: bool = False,
    overwrite_muscle_groups: bool = False,
    overwrite_pair_key: bool = False,
    overwrite_bodyweight: bool = False,
    overwrite_timed: bool = False,
) -> ExerciseArchive | None:
    """Upsert into shared (owner=None) or personal pool.

    create_missing=False: only update existing row (used by backfill so personal
    exercises in templates do not leak into shared catalog).
    """
    cleaned = " ".join(name.strip().split())
    if not cleaned:
        return None
    key = name_key(cleaned)
    item = await get_archive_item(session, cleaned, owner_user_id=owner_user_id)
    machine = _norm_machine(machine_name)
    pair = _norm_pair_key(superset_pair_key)
    bw = bool(bodyweight) if bodyweight is not None else False
    is_timed = bool(timed) if timed is not None else False
    if is_timed:
        bw = False
    if item is None:
        if not create_missing:
            return None
        item = ExerciseArchive(
            name=cleaned[:128],
            name_key=key,
            owner_user_id=owner_user_id,
            machine_name=machine,
            muscle_groups=muscle_groups,
            superset_pair_key=pair,
            bodyweight=bw if bodyweight is not None else False,
            timed=is_timed,
            target_sets=target_sets or 3,
            target_reps_min=target_reps_min or 8,
            target_reps_max=target_reps_max or 12,
            weight_step=weight_step if weight_step is not None else 2.5,
        )
        session.add(item)
        return item
    item.name = cleaned[:128]
    if overwrite_targets:
        if target_sets is not None:
            item.target_sets = target_sets
        if target_reps_min is not None:
            item.target_reps_min = target_reps_min
        if target_reps_max is not None:
            item.target_reps_max = target_reps_max
        if weight_step is not None:
            item.weight_step = weight_step
    if overwrite_machine:
        item.machine_name = machine
    elif machine and not item.machine_name:
        item.machine_name = machine
    if overwrite_muscle_groups:
        item.muscle_groups = muscle_groups
    elif muscle_groups and not item.muscle_groups:
        item.muscle_groups = muscle_groups
    if overwrite_pair_key:
        item.superset_pair_key = pair
    elif pair and not item.superset_pair_key:
        item.superset_pair_key = pair
    if overwrite_bodyweight:
        item.bodyweight = bool(bodyweight) if bodyweight is not None else False
    elif bodyweight and not item.bodyweight:
        item.bodyweight = True
    if overwrite_timed:
        item.timed = bool(timed) if timed is not None else False
        if item.timed:
            item.bodyweight = False
    elif timed and not item.timed:
        item.timed = True
        item.bodyweight = False
    return item


async def upsert_archive_for_actor(
    session: AsyncSession,
    name: str,
    *,
    actor_user_id: int,
    is_superadmin: bool,
    **kwargs,
) -> ExerciseArchive | None:
    """Superadmin → shared pool; everyone else → personal «Мои упражнения»."""
    owner = None if is_superadmin else actor_user_id
    return await upsert_archive(session, name, owner_user_id=owner, **kwargs)


async def find_archive_for_name(
    session: AsyncSession,
    name: str,
    *,
    viewer_user_id: int | None = None,
    crew_id: int | None = None,
) -> ExerciseArchive | None:
    """Existing row for this name: viewer personal, then crew mates, then shared, then any."""
    key = name_key(name)
    rows = list(
        (
            await session.execute(
                select(ExerciseArchive)
                .where(ExerciseArchive.name_key == key)
                .order_by(ExerciseArchive.id.asc())
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return None
    mates: set[int] = set()
    if crew_id is not None:
        from app.services.crew import crew_member_user_ids

        mates = await crew_member_user_ids(session, crew_id)

    def rank(item: ExerciseArchive) -> int:
        if viewer_user_id is not None and item.owner_user_id == viewer_user_id:
            return 0
        if item.owner_user_id is not None and item.owner_user_id in mates:
            return 1
        if item.owner_user_id is None:
            return 2
        return 3

    return min(rows, key=rank)


async def rename_archive_item(
    session: AsyncSession, item: ExerciseArchive, new_name: str
) -> ExerciseArchive:
    """Rename in place; if the same pool already has the new name, keep that row and drop this one."""
    cleaned = " ".join(new_name.strip().split())[:128]
    key = name_key(cleaned)
    if key == item.name_key:
        item.name = cleaned
        return item
    clash = await get_archive_item(session, cleaned, owner_user_id=item.owner_user_id)
    if clash is not None and clash.id != item.id:
        if not clash.machine_name and item.machine_name:
            clash.machine_name = item.machine_name
        if not clash.muscle_groups and item.muscle_groups:
            clash.muscle_groups = item.muscle_groups
        if not clash.superset_pair_key and item.superset_pair_key:
            clash.superset_pair_key = item.superset_pair_key
        await session.delete(item)
        return clash
    item.name = cleaned
    item.name_key = key
    return item


async def list_instances_by_name(
    session: AsyncSession, name: str
) -> list[TemplateExercise]:
    key = name_key(name)
    rows = (await session.execute(select(TemplateExercise))).scalars().all()
    return [ex for ex in rows if name_key(ex.name) == key]


ANY_OWNER: object = object()


async def _update_archive_rows(
    session: AsyncSession, name: str, owner_user_id, **fields
) -> None:
    """Update existing rows only. ANY_OWNER → every pool that has this name."""
    q = select(ExerciseArchive).where(ExerciseArchive.name_key == name_key(name))
    if owner_user_id is not ANY_OWNER:
        q = q.where(_owner_clause(owner_user_id))
    for item in (await session.execute(q)).scalars().all():
        for attr, value in fields.items():
            setattr(item, attr, value)


async def set_machine_for_exercise_name(
    session: AsyncSession,
    name: str,
    machine_name: str | None,
    *,
    owner_user_id=ANY_OWNER,
) -> int:
    """Set machine on archive row (+ TemplateExercise copies). Returns instance count."""
    machine = _norm_machine(machine_name)
    await _update_archive_rows(session, name, owner_user_id, machine_name=machine)
    instances = await list_instances_by_name(session, name)
    for ex in instances:
        ex.machine_name = machine
    return len(instances)


async def set_pair_key_for_exercise_name(
    session: AsyncSession,
    name: str,
    pair_key: str | None,
    *,
    owner_user_id=ANY_OWNER,
) -> int:
    """Set superset_pair_key on archive row (+ TemplateExercise copies)."""
    pair = _norm_pair_key(pair_key)
    await _update_archive_rows(session, name, owner_user_id, superset_pair_key=pair)
    instances = await list_instances_by_name(session, name)
    for ex in instances:
        ex.superset_pair_key = pair
    return len(instances)


async def set_bodyweight_for_exercise_name(
    session: AsyncSession,
    name: str,
    bodyweight: bool,
    *,
    owner_user_id=ANY_OWNER,
) -> int:
    """Set bodyweight on archive row (+ TemplateExercise copies)."""
    fields: dict = {"bodyweight": bool(bodyweight)}
    if bodyweight:
        fields["timed"] = False
    await _update_archive_rows(session, name, owner_user_id, **fields)
    instances = await list_instances_by_name(session, name)
    for ex in instances:
        ex.bodyweight = bool(bodyweight)
        if bodyweight:
            ex.timed = False
    return len(instances)


async def set_muscle_groups_for_exercise_name(
    session: AsyncSession,
    name: str,
    keys: list[str] | None,
    *,
    owner_user_id=ANY_OWNER,
) -> int:
    """Set muscle_groups JSON on archive row (+ TemplateExercise copies)."""
    from app.data.muscle_groups import serialize_muscle_groups

    raw = serialize_muscle_groups(keys)
    await _update_archive_rows(session, name, owner_user_id, muscle_groups=raw)
    instances = await list_instances_by_name(session, name)
    for ex in instances:
        ex.muscle_groups = raw
    return len(instances)


async def _any_archive_by_name(
    session: AsyncSession, name: str
) -> ExerciseArchive | None:
    """Prefer shared row, else any personal with this name_key."""
    key = name_key(name)
    shared = await get_archive_item(session, name, owner_user_id=None)
    if shared:
        return shared
    return (
        await session.execute(
            select(ExerciseArchive)
            .where(ExerciseArchive.name_key == key)
            .order_by(ExerciseArchive.id.asc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def resolve_machine_for_name(
    session: AsyncSession, name: str
) -> str | None:
    arch = await _any_archive_by_name(session, name)
    if arch and arch.machine_name:
        return arch.machine_name
    for ex in await list_instances_by_name(session, name):
        if ex.machine_name:
            return ex.machine_name
    return None


async def resolve_pair_key_for_name(
    session: AsyncSession, name: str
) -> str | None:
    arch = await _any_archive_by_name(session, name)
    if arch and arch.superset_pair_key:
        return arch.superset_pair_key
    for ex in await list_instances_by_name(session, name):
        if ex.superset_pair_key:
            return ex.superset_pair_key
    return None


async def resolve_bodyweight_for_name(
    session: AsyncSession, name: str
) -> bool:
    arch = await _any_archive_by_name(session, name)
    if arch and getattr(arch, "timed", False):
        return False
    if arch and arch.bodyweight:
        return True
    for ex in await list_instances_by_name(session, name):
        if getattr(ex, "timed", False):
            return False
        if ex.bodyweight:
            return True
    return False


async def resolve_timed_for_name(session: AsyncSession, name: str) -> bool:
    """Stored ``timed`` wins. The name heuristic is only for a brand-new name."""
    arch = await _any_archive_by_name(session, name)
    if arch is not None:
        return bool(getattr(arch, "timed", False))
    instances = await list_instances_by_name(session, name)
    if instances:
        return any(bool(getattr(ex, "timed", False)) for ex in instances)
    from app.services.timed_migrate import name_looks_timed

    return name_looks_timed(name)


async def set_timed_for_exercise_name(
    session: AsyncSession,
    name: str,
    timed: bool,
    *,
    owner_user_id=ANY_OWNER,
) -> int:
    """Set timed on the archive row and every template copy of this name.

    A hold is not also bodyweight. Turning the flag off leaves bodyweight
    as it was, so the load toggle can put it back on reps.
    """
    hold = bool(timed)
    fields: dict = {"timed": hold}
    if hold:
        fields["bodyweight"] = False
    await _update_archive_rows(session, name, owner_user_id, **fields)
    instances = await list_instances_by_name(session, name)
    for ex in instances:
        ex.timed = hold
        if hold:
            ex.bodyweight = False
    return len(instances)


async def resolve_muscle_groups_for_name(
    session: AsyncSession, name: str
) -> str | None:
    arch = await _any_archive_by_name(session, name)
    if arch and arch.muscle_groups:
        return arch.muscle_groups
    for ex in await list_instances_by_name(session, name):
        if ex.muscle_groups:
            return ex.muscle_groups
    return None


async def sync_machines_from_archive(session: AsyncSession) -> int:
    """
    One-shot / startup reconcile:
    1) Prefer non-empty TemplateExercise.machine → archive (if archive empty)
    2) Prefer archive.machine → all TemplateExercise copies
    3) If multiple TE disagree, pick the first non-empty and propagate
    Returns number of TemplateExercise rows touched.
    """
    archives: dict[str, ExerciseArchive] = {}
    for a in (
        await session.execute(
            select(ExerciseArchive).order_by(
                ExerciseArchive.owner_user_id.asc().nullsfirst(), ExerciseArchive.id
            )
        )
    ).scalars().all():
        archives.setdefault(a.name_key, a)
    by_key: dict[str, list[TemplateExercise]] = {}
    for ex in (await session.execute(select(TemplateExercise))).scalars().all():
        by_key.setdefault(name_key(ex.name), []).append(ex)

    touched = 0
    all_keys = set(archives) | set(by_key)
    for key in all_keys:
        instances = by_key.get(key) or []
        arch = archives.get(key)

        candidates: list[str] = []
        if arch and arch.machine_name:
            candidates.append(arch.machine_name)
        for ex in instances:
            if ex.machine_name:
                candidates.append(ex.machine_name)

        if arch and arch.machine_name:
            canonical = _norm_machine(arch.machine_name)
        elif candidates:
            canonical = _norm_machine(candidates[0])
        else:
            canonical = None

        if arch is None and instances:
            arch = await upsert_archive(
                session,
                instances[0].name,
                target_sets=instances[0].target_sets,
                target_reps_min=instances[0].target_reps_min,
                target_reps_max=instances[0].target_reps_max,
                weight_step=instances[0].weight_step,
                machine_name=canonical,
                superset_pair_key=instances[0].superset_pair_key,
                bodyweight=bool(instances[0].bodyweight),
                overwrite_machine=True,
                overwrite_targets=True,
                overwrite_pair_key=True,
                overwrite_bodyweight=True,
            )
            if arch:
                archives[key] = arch
        elif arch is not None and arch.machine_name != canonical:
            arch.machine_name = canonical

        for ex in instances:
            if ex.machine_name != canonical:
                ex.machine_name = canonical
                touched += 1

    await session.commit()
    return touched


async def list_archive(
    session: AsyncSession,
    *,
    owner_user_id: int | None = None,
    shared_only: bool = False,
) -> list[ExerciseArchive]:
    """List archive rows.

    - shared_only=True → curated shared catalog (owner IS NULL)
    - owner_user_id set → that user's personal pool only
    - both default False/None → shared only (safe default)
    """
    q = select(ExerciseArchive).order_by(ExerciseArchive.name)
    if owner_user_id is not None:
        q = q.where(ExerciseArchive.owner_user_id == owner_user_id)
    else:
        q = q.where(ExerciseArchive.owner_user_id.is_(None))
    # shared_only kept for call-site clarity; same as owner_user_id is None
    _ = shared_only
    return list((await session.execute(q)).scalars().all())


async def list_archive_visible(
    session: AsyncSession,
    *,
    viewer_user_id: int,
    crew_id: int | None = None,
    prefer_personal: bool = False,
) -> list[ExerciseArchive]:
    """Shared catalog + viewer's personal + personal of crew mates (if crew_id).

    prefer_personal=True: on name clash keep viewer's row, then crew mate's, then shared.
    """
    owner_ids: set[int] = {viewer_user_id}
    if crew_id is not None:
        from app.services.crew import crew_member_user_ids

        owner_ids |= await crew_member_user_ids(session, crew_id)

    rows = list(
        (
            await session.execute(
                select(ExerciseArchive)
                .where(
                    or_(
                        ExerciseArchive.owner_user_id.is_(None),
                        ExerciseArchive.owner_user_id.in_(owner_ids),
                    )
                )
                .order_by(ExerciseArchive.owner_user_id.asc().nullsfirst(), ExerciseArchive.name)
            )
        )
        .scalars()
        .all()
    )
    if prefer_personal:
        def _rank(item: ExerciseArchive) -> int:
            if item.owner_user_id == viewer_user_id:
                return 0
            return 1 if item.owner_user_id is not None else 2

        rows.sort(key=lambda it: (_rank(it), (it.name or "").lower()))
    seen: set[str] = set()
    out: list[ExerciseArchive] = []
    for item in rows:
        if item.name_key in seen:
            continue
        seen.add(item.name_key)
        out.append(item)
    return out


async def list_pool(
    session: AsyncSession,
    *,
    viewer_user_id: int,
    crew_id: int | None = None,
    scope: str = "mine",
) -> list[ExerciseArchive]:
    """Scoped exercise pool for add/create menus.

    scope=mine → viewer's personal «Мои упражнения» only.
    scope=archive → shared catalog + crew mates' personal (not viewer's own).
    """
    scope_key = (scope or "mine").strip().lower()
    if scope_key in {"mine", "m", "my", "moi"}:
        return await list_archive(session, owner_user_id=viewer_user_id)

    # archive: shared + mates, exclude viewer's personal (they have «Мои»)
    owner_ids: set[int] = set()
    if crew_id is not None:
        from app.services.crew import crew_member_user_ids

        owner_ids = await crew_member_user_ids(session, crew_id)
        owner_ids.discard(viewer_user_id)

    clauses = [ExerciseArchive.owner_user_id.is_(None)]
    if owner_ids:
        clauses.append(ExerciseArchive.owner_user_id.in_(owner_ids))
    rows = list(
        (
            await session.execute(
                select(ExerciseArchive)
                .where(or_(*clauses))
                .order_by(
                    ExerciseArchive.owner_user_id.asc().nullsfirst(),
                    ExerciseArchive.name,
                )
            )
        )
        .scalars()
        .all()
    )
    seen: set[str] = set()
    out: list[ExerciseArchive] = []
    for item in rows:
        if item.name_key in seen:
            continue
        seen.add(item.name_key)
        out.append(item)
    return out


async def sync_catalog(
    session: AsyncSession,
    *,
    viewer_user_id: int | None = None,
    crew_id: int | None = None,
) -> list[ExerciseArchive]:
    """Refresh shared from templates (no new shared leaks), return visible pool."""
    await backfill_archive(session)
    if viewer_user_id is not None:
        return await list_archive_visible(
            session, viewer_user_id=viewer_user_id, crew_id=crew_id
        )
    return await list_archive(session)


async def backfill_archive(session: AsyncSession) -> int:
    """Update existing shared rows from templates/logs; do not create new shared."""
    before = (
        await session.execute(
            select(ExerciseArchive).where(ExerciseArchive.owner_user_id.is_(None))
        )
    ).scalars().all()
    start = len(before)

    templates = (await session.execute(select(TemplateExercise))).scalars().all()
    for ex in templates:
        await upsert_archive(
            session,
            ex.name,
            owner_user_id=None,
            create_missing=False,
            target_sets=ex.target_sets,
            target_reps_min=ex.target_reps_min,
            target_reps_max=ex.target_reps_max,
            weight_step=ex.weight_step,
            machine_name=ex.machine_name,
            muscle_groups=ex.muscle_groups,
            superset_pair_key=ex.superset_pair_key,
            bodyweight=bool(ex.bodyweight),
            overwrite_targets=True,
            overwrite_machine=False,
            overwrite_muscle_groups=False,
            overwrite_pair_key=False,
            overwrite_bodyweight=False,
        )

    names = (await session.execute(select(SessionSet.exercise_name).distinct())).scalars().all()
    for raw in names:
        await upsert_archive(
            session, raw, owner_user_id=None, create_missing=False, overwrite_targets=False
        )

    await session.commit()
    after = (
        await session.execute(
            select(ExerciseArchive).where(ExerciseArchive.owner_user_id.is_(None))
        )
    ).scalars().all()
    return len(after) - start


async def add_exercise_to_template(
    session: AsyncSession,
    template_id: int,
    *,
    name: str,
    target_sets: int,
    target_reps_min: int,
    target_reps_max: int,
    weight_step: float,
    machine_name: str | None = None,
    muscle_groups: str | None = None,
    superset_pair_key: str | None = None,
    bodyweight: bool | None = None,
    timed: bool | None = None,
    archive_owner_id: int | None = None,
) -> tuple[TemplateExercise | None, str]:
    """archive_owner_id=None → shared; set → personal «Мои упражнения»."""
    tpl = await session.get(WorkoutTemplate, template_id)
    if not tpl:
        return None, "Шаблон не найден"

    key = name_key(name)
    existing = (
        await session.execute(
            select(TemplateExercise).where(TemplateExercise.template_id == template_id)
        )
    ).scalars().all()
    if any(name_key(ex.name) == key for ex in existing):
        return None, "Это упражнение уже есть в шаблоне"

    machine = _norm_machine(machine_name)
    if machine is None:
        machine = await resolve_machine_for_name(session, name)
    pair = _norm_pair_key(superset_pair_key)
    if pair is None:
        pair = await resolve_pair_key_for_name(session, name)
    bw = bool(bodyweight) if bodyweight is not None else await resolve_bodyweight_for_name(
        session, name
    )
    hold = bool(timed) if timed is not None else await resolve_timed_for_name(session, name)
    if hold:
        bw = False
    muscles = muscle_groups
    if muscles is None:
        muscles = await resolve_muscle_groups_for_name(session, name)

    last = max(existing, key=lambda e: e.position) if existing else None
    pos = (last.position + 1) if last else 0
    item = TemplateExercise(
        template_id=template_id,
        name=name.strip()[:128],
        machine_name=machine,
        muscle_groups=muscles,
        superset_pair_key=pair,
        bodyweight=bw,
        timed=hold,
        position=pos,
        target_sets=target_sets,
        target_reps_min=target_reps_min,
        target_reps_max=target_reps_max,
        weight_step=weight_step,
    )
    session.add(item)
    await upsert_archive(
        session,
        name,
        owner_user_id=archive_owner_id,
        target_sets=target_sets,
        target_reps_min=target_reps_min,
        target_reps_max=target_reps_max,
        weight_step=weight_step,
        machine_name=machine,
        muscle_groups=muscles,
        superset_pair_key=pair,
        bodyweight=bw,
        timed=hold,
        overwrite_targets=True,
        overwrite_machine=bool(machine_name is not None),
        overwrite_muscle_groups=bool(muscle_groups is not None),
        overwrite_pair_key=bool(superset_pair_key is not None),
        overwrite_bodyweight=bool(bodyweight is not None),
        overwrite_timed=bool(timed is not None) or hold,
    )
    if machine is not None:
        await set_machine_for_exercise_name(
            session, name, machine, owner_user_id=archive_owner_id
        )
    return item, "ok"
