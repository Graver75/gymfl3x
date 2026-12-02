"""Agent tool registry: schemas + handlers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.db.models import SessionSet, TemplateExercise, WorkoutSession
from app.services.agent.context import AgentContext
from app.services.agent.drafts import (
    base_dict,
    discard_open_drafts,
    draft_dict,
    get_open_draft,
    open_draft_for_crew,
    open_draft_new_program,
    save_draft_dict,
)
from app.services.agent.keys import find_exercise, template_index
from app.services.archive import find_archive_for_name, list_archive_visible, name_key
from app.services.crew import (
    list_user_crews,
    set_active_program,
)
from app.services.program_proposal import (
    add_exercise,
    add_template,
    compact_program,
    delete_exercise,
    delete_template,
    load_proposal_votes,
    open_proposal,
    rename_exercise,
    rename_template,
    set_day,
    set_targets,
    snapshot_live,
)
from app.services.users import (
    default_short_code,
    effective_experience_months,
    set_experience_months,
)
from app.services.progression import phase_from_experience
from app.services.metrics_log import log_body_weight

Handler = Callable[[AgentContext, dict[str, Any]], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params_schema: dict[str, Any]
    handler: Handler
    mutates: bool = False


def _ok(**payload: Any) -> dict[str, Any]:
    return {"ok": True, **payload}


def _err(msg: str) -> dict[str, Any]:
    return {"ok": False, "error": msg}


def _require_draft(ctx: AgentContext) -> dict[str, Any] | None:
    if ctx.draft is None or ctx.draft.status not in {"open", "submitted"}:
        return _err("Нет открытого черновика. Сначала open_draft.")
    if ctx.draft.status == "submitted":
        ctx.draft.status = "open"
    return None


# ── handlers ──────────────────────────────────────────────────────────────


async def _get_profile(ctx: AgentContext, _args: dict[str, Any]) -> dict[str, Any]:
    u = ctx.user
    return _ok(
        profile={
            "display_name": u.display_name,
            "age": u.age,
            "body_weight": u.body_weight,
            "height_cm": u.height_cm,
            "sex": u.sex,
            "experience_months": effective_experience_months(u),
            "phase": getattr(u.phase, "value", u.phase),
            "onboarding_done": bool(u.onboarding_done),
            "active_crew_id": u.active_crew_id,
            "missing": [
                k
                for k, v in {
                    "display_name": u.display_name and u.display_name != "Athlete",
                    "body_weight": u.body_weight is not None,
                    "experience_months": u.experience_months is not None,
                    "sex": u.sex in {"male", "female"},
                }.items()
                if not v
            ],
        }
    )


async def _list_programs(ctx: AgentContext, _args: dict[str, Any]) -> dict[str, Any]:
    if getattr(ctx.user, "is_admin", False):
        from app.services.crew import list_crews

        crews = await list_crews(ctx.session)
    else:
        crews = await list_user_crews(ctx.session, ctx.user.id)
    open_d = await get_open_draft(ctx.session, ctx.user.id)
    from app.services.rotation import normalize_mode

    items = []
    for c in crews:
        items.append(
            {
                "crew_id": c.id,
                "name": c.name,
                "kind": getattr(c.kind, "value", c.kind),
                "schedule_mode": normalize_mode(getattr(c, "schedule_mode", None)),
                "active": c.id == ctx.user.active_crew_id,
                "has_open_draft": bool(open_d and open_d.crew_id == c.id),
            }
        )
    return _ok(
        programs=items,
        open_draft_id=open_d.id if open_d else None,
        open_draft_new=bool(open_d and open_d.crew_id is None),
    )


async def _get_program(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    if ctx.draft is not None and ctx.draft.status in {"open", "submitted"}:
        data = draft_dict(ctx.draft)
        return _ok(
            source="draft",
            draft_id=ctx.draft.id,
            crew_id=ctx.draft.crew_id,
            new_name=ctx.draft.new_name,
            program=compact_program(data),
        )
    crew_id = ctx.resolve_crew_id(args.get("crew_id"))
    if crew_id is None:
        return _err("Нет активной программы.")
    if not await ctx.can_access_crew(crew_id):
        return _err("Нет доступа к этой программе.")
    live = await snapshot_live(ctx.session, crew_id)
    program = compact_program(live)
    if program.get("schedule_mode") == "rotation":
        from app.services.rotation import next_rotation_template

        nxt = await next_rotation_template(
            ctx.session, user_id=ctx.user.id, crew_id=crew_id
        )
        program["your_next_day"] = nxt.name if nxt else None
    return _ok(source="live", crew_id=crew_id, program=program)


async def _search_exercises(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    query = (args.get("query") or "").strip().lower()
    muscle = (args.get("muscle_group") or "").strip().lower()
    limit = max(1, min(int(args.get("limit") or 15), 30))
    rows = await list_archive_visible(
        ctx.session,
        viewer_user_id=ctx.user.id,
        crew_id=ctx.user.active_crew_id,
        prefer_personal=True,
    )
    out = []
    for r in rows:
        if query and query not in (r.name or "").lower() and query not in (r.name_key or ""):
            continue
        if muscle and muscle not in (r.muscle_groups or "").lower():
            continue
        out.append(
            {
                "name": r.name,
                "machine_name": r.machine_name,
                "muscle_groups": r.muscle_groups,
                "bodyweight": bool(r.bodyweight) and not bool(getattr(r, "timed", False)),
                "timed": bool(getattr(r, "timed", False)),
                "target_sets": r.target_sets,
                "target_reps_min": r.target_reps_min,
                "target_reps_max": r.target_reps_max,
                "weight_step": r.weight_step,
                "personal": r.owner_user_id is not None,
            }
        )
        if len(out) >= limit:
            break
    return _ok(exercises=out, count=len(out))


async def _get_exercise_history(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    name = (args.get("name") or "").strip()
    if len(name) < 2:
        return _err("Укажи имя упражнения.")
    key = name_key(name)
    q = (
        select(SessionSet)
        .join(WorkoutSession, WorkoutSession.id == SessionSet.session_id)
        .outerjoin(TemplateExercise, TemplateExercise.id == SessionSet.exercise_id)
        .where(
            WorkoutSession.user_id == ctx.user.id,
            TemplateExercise.name.is_not(None),
        )
        .order_by(SessionSet.id.desc())
        .limit(40)
        .options(selectinload(SessionSet.exercise))
    )
    rows = list((await ctx.session.execute(q)).scalars().all())
    sets = []
    for s in rows:
        ex_name = s.exercise.name if s.exercise else ""
        if name_key(ex_name) != key and name.lower() not in ex_name.lower():
            continue
        sets.append(
            {
                "kg": s.weight,
                "reps": s.reps,
                "sec": getattr(s, "duration_sec", None),
                "set": s.set_number,
                "session_id": s.session_id,
            }
        )
        if len(sets) >= 12:
            break
    return _ok(name=name, recent_sets=sets)


async def _update_profile(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    u = ctx.user
    changed: list[str] = []
    if "display_name" in args and args["display_name"]:
        name = str(args["display_name"]).strip()[:64]
        if len(name) >= 1:
            u.display_name = name
            if not u.short_code or u.short_code == "?":
                u.short_code = default_short_code(name)
            changed.append("display_name")
    if "age" in args and args["age"] is not None:
        try:
            age = int(args["age"])
            if 10 <= age <= 100:
                u.age = age
                changed.append("age")
        except (TypeError, ValueError):
            pass
    if "body_weight" in args and args["body_weight"] is not None:
        try:
            bw = float(args["body_weight"])
            if 30 <= bw <= 300:
                u.body_weight = bw
                await log_body_weight(ctx.session, u.id, bw)
                changed.append("body_weight")
        except (TypeError, ValueError):
            pass
    if "height_cm" in args and args["height_cm"] is not None:
        try:
            h = float(args["height_cm"])
            if 100 <= h <= 250:
                u.height_cm = h
                changed.append("height_cm")
        except (TypeError, ValueError):
            pass
    if "sex" in args and args["sex"] in {"male", "female"}:
        u.sex = args["sex"]
        changed.append("sex")
    if "experience_months" in args and args["experience_months"] is not None:
        try:
            months = int(args["experience_months"])
            if 0 <= months <= 600:
                set_experience_months(u, months)
                u.phase = phase_from_experience(months)
                changed.append("experience_months")
        except (TypeError, ValueError):
            pass

    has_name = bool(u.display_name and u.display_name.strip() and u.display_name != "Athlete")
    has_weight = u.body_weight is not None
    has_exp = u.experience_months is not None
    has_sex = u.sex in {"male", "female"}
    just_finished = False
    if has_name and has_weight and has_exp and has_sex and not u.onboarding_done:
        from app.services.crew import ensure_solo_crew, fix_active_crew

        u.onboarding_done = True
        await ensure_solo_crew(ctx.session, u)
        await fix_active_crew(ctx.session, u)
        just_finished = True
        changed.append("onboarding_done")

    if changed:
        ctx.log(f"update_profile({', '.join(changed)})")
    return _ok(
        changed=changed,
        onboarding_done=bool(u.onboarding_done),
        just_finished_onboarding=just_finished,
        missing=[
            k
            for k, ok in {
                "display_name": has_name,
                "body_weight": has_weight,
                "experience_months": has_exp,
                "sex": has_sex,
            }.items()
            if not ok
        ],
    )


async def _remember_fact(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.db.models import NnCoachMemory
    from app.services.nn_memory import MAX_MEMORIES, MAX_MEMORY_LEN, memory_count

    text = " ".join(str(args.get("text") or "").split()).strip()
    if len(text) < 2:
        return _err("Пустой факт.")
    if len(text) > MAX_MEMORY_LEN:
        text = text[: MAX_MEMORY_LEN - 1] + "…"
    count = await memory_count(ctx.session, ctx.user.id)
    if count >= MAX_MEMORIES:
        oldest = (
            await ctx.session.execute(
                select(NnCoachMemory)
                .where(NnCoachMemory.user_id == ctx.user.id)
                .order_by(NnCoachMemory.id.asc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if oldest:
            await ctx.session.delete(oldest)
    ctx.session.add(NnCoachMemory(user_id=ctx.user.id, content=text))
    await ctx.session.flush()
    ctx.log(f"remember_fact({text[:60]})")
    return _ok(saved=text)


async def _report_bug(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.bug_reports import (
        build_context_snapshot,
        create_bug_report,
        ping_admins_about_bug,
    )

    description = str(args.get("description") or "").strip()
    if len(description) < 5:
        return _err("Опиши баг подробнее (что случилось, где нажал).")
    title = str(args.get("title") or "").strip() or None
    kind = (ctx.kind or "chat").strip() or "chat"
    try:
        context = await build_context_snapshot(
            ctx.session,
            user=ctx.user,
            kind=kind,
            chat_id=ctx.chat_id,
            recent_screen=ctx.recent_screen,
            question=ctx.question or description,
            history=ctx.history,
            group_chat_db_id=ctx.group_chat_db_id,
        )
        row = await create_bug_report(
            ctx.session,
            user=ctx.user,
            description=description,
            title=title,
            kind=kind,
            chat_id=ctx.chat_id,
            crew_id=ctx.default_crew_id or ctx.user.active_crew_id,
            group_chat_db_id=ctx.group_chat_db_id,
            context=context,
        )
        await ctx.session.flush()
    except ValueError as e:
        return _err(str(e))
    except Exception:
        return _err("Не удалось сохранить баг-репорт.")
    name = (ctx.user.display_name or ctx.user.short_code or f"#{ctx.user.id}").strip()
    try:
        await ping_admins_about_bug(ctx.bot, row, user_name=name)
    except Exception:
        pass
    ctx.log(f"report_bug(#{row.id})")
    return _ok(
        id=int(row.id),
        status="open",
        message=(
            f"Баг #{int(row.id)} записан, админам ушёл пинг. "
            "Спасибо — разберём."
        ),
    )


async def _export_excel(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.excel_export import build_workbook, normalize_filename, send_excel_document

    if ctx.bot is None or ctx.chat_id is None:
        return _err("Нет чата для отправки файла.")
    sheets_raw = args.get("sheets")
    if not isinstance(sheets_raw, list) or not sheets_raw:
        return _err("Нужен sheets: [{name, headers, rows}, …].")
    sheets: list[dict[str, Any]] = []
    for item in sheets_raw:
        if not isinstance(item, dict):
            continue
        headers = item.get("headers") or []
        rows = item.get("rows") or []
        if not isinstance(headers, list) or not isinstance(rows, list):
            continue
        sheets.append(
            {
                "name": str(item.get("name") or "Sheet"),
                "headers": [str(h) for h in headers],
                "rows": rows,
            }
        )
    if not sheets:
        return _err("Пустые листы.")
    try:
        data = build_workbook(sheets)
    except ValueError as e:
        return _err(str(e))
    except Exception:
        return _err("Не удалось собрать Excel.")
    fname = normalize_filename(str(args.get("filename") or "export"))
    caption = str(args.get("caption") or "").strip() or None
    try:
        mid = await send_excel_document(
            ctx.bot,
            int(ctx.chat_id),
            data=data,
            filename=fname,
            caption=caption,
        )
    except Exception:
        return _err("Не удалось отправить файл в Telegram.")
    total_rows = sum(len(s.get("rows") or []) for s in sheets)
    ctx.log(f"export_excel({fname}, sheets={len(sheets)}, rows={total_rows})")
    return _ok(
        filename=fname,
        sheets=len(sheets),
        rows=total_rows,
        message_id=mid,
        message=f"Файл «{fname}» отправлен в чат.",
    )


async def _open_draft(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    crew_id = args.get("crew_id")
    new_name = (args.get("new_program_name") or "").strip()
    if crew_id is not None and new_name:
        return _err("Укажи либо crew_id, либо new_program_name.")
    if new_name:
        if ctx.forbid_new_program or ctx.default_crew_id is not None:
            # Group chat: always edit the chat program, ignore new_program_name
            crew_id = ctx.default_crew_id
            new_name = ""
        else:
            row = await open_draft_new_program(ctx.session, ctx.user.id, new_name)
            ctx.draft = row
            ctx.log(f"open_draft(new «{new_name}»)")
            return _ok(
                draft_id=row.id,
                new_program=True,
                name=row.new_name,
                program=compact_program(draft_dict(row)),
            )
    if crew_id is None:
        crew_id = ctx.resolve_crew_id(None)
    else:
        try:
            crew_id = int(crew_id)
        except (TypeError, ValueError):
            return _err("Некорректный crew_id.")
    if crew_id is None:
        return _err("Нет активной программы — укажи new_program_name.")
    if not await ctx.can_access_crew(crew_id):
        return _err("Нет доступа к этой программе.")
    row = await open_draft_for_crew(ctx.session, ctx.user.id, crew_id)
    ctx.draft = row
    ctx.log(f"open_draft(crew={crew_id})")
    return _ok(
        draft_id=row.id,
        crew_id=crew_id,
        program=compact_program(draft_dict(row)),
    )


async def _get_vote_status(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    crew_id = ctx.resolve_crew_id(args.get("crew_id"))
    if crew_id is None:
        return _err("Нет активной программы.")
    if not await ctx.can_access_crew(crew_id):
        return _err("Нет доступа.")
    pending = await open_proposal(ctx.session, crew_id)
    if pending is None:
        return _ok(open=False, message="Открытого голосования нет.")
    votes = await load_proposal_votes(ctx.session, int(pending.id))
    from app.handlers.proposal import _voters

    voters = _voters(pending.voter_ids_json)
    roster = []
    for v in voters:
        uid = int(v["id"])
        roster.append(
            {
                "id": uid,
                "name": v["name"],
                "vote": votes.get(uid) or "waiting",
            }
        )
    waiting = [r["name"] for r in roster if r["vote"] in {"waiting", "yes_stale"}]
    return _ok(
        open=True,
        proposal_id=int(pending.id),
        status=pending.status,
        blurb=(pending.blurb or "")[:500],
        roster=roster,
        waiting=waiting,
    )


async def _add_day(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    name = str(args.get("name") or "").strip()
    msg = add_template(data, name)
    if msg:
        return _err(msg)
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    key = data["templates"][-1]["key"]
    ctx.log(f"add_day(«{name}»)")
    return _ok(day_key=key, name=name[:128])


async def _rename_day(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    ti = template_index(data, args.get("day_key"))
    if ti is None:
        return _err("День не найден.")
    name = str(args.get("name") or "").strip()
    msg = rename_template(data, ti, name)
    if msg:
        return _err(msg)
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    ctx.log(f"rename_day→«{name}»")
    return _ok(day_key=args.get("day_key"), name=name[:128])


async def _delete_day(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    ti = template_index(data, args.get("day_key"))
    if ti is None:
        return _err("День не найден.")
    name = data["templates"][ti].get("name")
    msg = delete_template(data, ti)
    if msg:
        return _err(msg)
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    ctx.log(f"delete_day(«{name}»)")
    return _ok(deleted=True)


async def _add_exercise(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    ti = template_index(data, args.get("day_key"))
    if ti is None:
        return _err("День не найден (day_key).")
    name = str(args.get("name") or "").strip()
    if len(name) < 2:
        return _err("Слишком короткое название.")
    try:
        sets = int(args.get("sets") or 3)
        rmin = int(args.get("reps_min") or 8)
        rmax = int(args.get("reps_max") or rmin)
        step = float(args.get("weight_step") or 2.5)
    except (TypeError, ValueError):
        return _err("Некорректные sets/reps/step.")
    if not (1 <= sets <= 20 and 1 <= rmin <= rmax <= 100 and 0 < step <= 100):
        return _err("Цели вне допустимого диапазона.")

    archive = await find_archive_for_name(
        ctx.session,
        name,
        viewer_user_id=ctx.user.id,
        crew_id=ctx.draft.crew_id or ctx.user.active_crew_id,  # type: ignore[union-attr]
    )
    custom = archive is None
    machine = args.get("machine") or (archive.machine_name if archive else None)
    muscles = args.get("muscle_groups")
    if muscles is None and archive:
        muscles = archive.muscle_groups
    from app.services.timed_migrate import name_looks_timed

    if "timed" in args:
        timed = bool(args.get("timed"))
    elif archive is not None:
        timed = bool(getattr(archive, "timed", False))
    else:
        timed = name_looks_timed(name)
    bodyweight = bool(args.get("bodyweight")) if "bodyweight" in args else (
        bool(archive.bodyweight) if archive else False
    )
    if timed:
        bodyweight = False
    elif bodyweight:
        timed = False
    if archive and not args.get("sets"):
        sets = int(archive.target_sets or sets)
        rmin = int(archive.target_reps_min or rmin)
        rmax = int(archive.target_reps_max or rmax)
        step = float(archive.weight_step or step)

    msg = add_exercise(
        data,
        ti,
        name,
        sets,
        rmin,
        rmax,
        step,
        machine_name=machine,
        muscle_groups=muscles if isinstance(muscles, str) else (
            json.dumps(muscles, ensure_ascii=False) if muscles else None
        ),
        bodyweight=bodyweight,
        timed=timed,
    )
    if msg:
        return _err(msg)
    ex = data["templates"][ti]["exercises"][-1]
    if custom:
        ex["custom"] = True
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    ctx.log(f"add_exercise(«{name}» {sets}×{rmin}-{rmax})")
    return _ok(ex_key=ex["key"], name=name, custom=custom, from_catalog=not custom)


async def _update_exercise(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    found = find_exercise(data, str(args.get("ex_key") or ""))
    if found is None:
        return _err("Упражнение не найдено.")
    ti, ei, ex = found
    if "name" in args and args["name"]:
        msg = rename_exercise(data, ti, ei, str(args["name"]))
        if msg:
            return _err(msg)
    targets_touched = any(k in args for k in ("sets", "reps_min", "reps_max", "weight_step"))
    if targets_touched:
        sets = int(args.get("sets") if args.get("sets") is not None else ex.get("target_sets") or 3)
        rmin = int(
            args.get("reps_min") if args.get("reps_min") is not None else ex.get("target_reps_min") or 8
        )
        rmax = int(
            args.get("reps_max") if args.get("reps_max") is not None else ex.get("target_reps_max") or rmin
        )
        step = float(
            args.get("weight_step")
            if args.get("weight_step") is not None
            else ex.get("weight_step") or 2.5
        )
        msg = set_targets(data, ti, ei, sets, rmin, rmax, step)
        if msg:
            return _err(msg)
    if "machine" in args:
        data["templates"][ti]["exercises"][ei]["machine_name"] = args.get("machine")
    if "muscle_groups" in args:
        mg = args.get("muscle_groups")
        data["templates"][ti]["exercises"][ei]["muscle_groups"] = (
            mg if isinstance(mg, str) else (json.dumps(mg, ensure_ascii=False) if mg else None)
        )
    if "timed" in args:
        hold = bool(args.get("timed"))
        data["templates"][ti]["exercises"][ei]["timed"] = hold
        if hold:
            data["templates"][ti]["exercises"][ei]["bodyweight"] = False
    if "bodyweight" in args:
        bw = bool(args.get("bodyweight"))
        data["templates"][ti]["exercises"][ei]["bodyweight"] = bw
        if bw:
            data["templates"][ti]["exercises"][ei]["timed"] = False
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    ctx.log(f"update_exercise({args.get('ex_key')})")
    return _ok(ex_key=args.get("ex_key"), exercise=data["templates"][ti]["exercises"][ei])


async def _remove_exercise(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    found = find_exercise(data, str(args.get("ex_key") or ""))
    if found is None:
        return _err("Упражнение не найдено.")
    ti, ei, ex = found
    name = ex.get("name")
    msg = delete_exercise(data, ti, ei)
    if msg:
        return _err(msg)
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    ctx.log(f"remove_exercise(«{name}»)")
    return _ok(deleted=True)


async def _replace_exercise(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Atomically replace exercise at the same position."""
    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    found = find_exercise(data, str(args.get("ex_key") or ""))
    if found is None:
        return _err("Упражнение не найдено (ex_key).")
    ti, ei, old = found
    old_name = old.get("name")
    new_name = str(args.get("name") or "").strip()
    if len(new_name) < 2:
        return _err("Укажи новое название (name).")
    try:
        sets = int(
            args["sets"] if args.get("sets") is not None else old.get("target_sets") or 3
        )
        rmin = int(
            args["reps_min"]
            if args.get("reps_min") is not None
            else old.get("target_reps_min") or 8
        )
        rmax = int(
            args["reps_max"]
            if args.get("reps_max") is not None
            else old.get("target_reps_max") or rmin
        )
        step = float(
            args["weight_step"]
            if args.get("weight_step") is not None
            else old.get("weight_step") or 2.5
        )
    except (TypeError, ValueError):
        return _err("Некорректные sets/reps/step.")
    if not (1 <= sets <= 20 and 1 <= rmin <= rmax <= 100 and 0 < step <= 100):
        return _err("Цели вне допустимого диапазона.")

    same_exercise = name_key(new_name) == name_key(old_name or "")
    archive = None
    if not same_exercise:
        archive = await find_archive_for_name(
            ctx.session,
            new_name,
            viewer_user_id=ctx.user.id,
            crew_id=ctx.draft.crew_id or ctx.user.active_crew_id,  # type: ignore[union-attr]
        )
    machine = args.get("machine") or (archive.machine_name if archive else old.get("machine_name"))
    muscles = args.get("muscle_groups")
    if muscles is None and archive:
        muscles = archive.muscle_groups
    elif muscles is None:
        muscles = old.get("muscle_groups")
    from app.services.timed_migrate import name_looks_timed

    if "timed" in args:
        timed = bool(args.get("timed"))
    elif archive is not None:
        timed = bool(getattr(archive, "timed", False))
    elif same_exercise:
        timed = bool(old.get("timed"))
    else:
        timed = name_looks_timed(new_name)
    bodyweight = (
        bool(args.get("bodyweight"))
        if "bodyweight" in args
        else (bool(archive.bodyweight) if archive else bool(old.get("bodyweight")))
    )
    if timed:
        bodyweight = False
    elif bodyweight:
        timed = False
    if archive and args.get("sets") is None:
        sets = int(archive.target_sets or sets)
        rmin = int(archive.target_reps_min or rmin)
        rmax = int(archive.target_reps_max or rmax)
        step = float(archive.weight_step or step)

    from app.services.program_proposal import new_key

    replacement = {
        "key": old.get("key") if same_exercise and old.get("key") else new_key("ex"),
        "live_id": old.get("live_id") if same_exercise else None,
        "name": new_name[:128],
        "machine_name": machine,
        "muscle_groups": (
            muscles
            if isinstance(muscles, str)
            else (json.dumps(muscles, ensure_ascii=False) if muscles else None)
        ),
        "superset_pair_key": old.get("superset_pair_key"),
        "bodyweight": bool(bodyweight),
        "timed": bool(timed),
        "position": ei,
        "target_sets": sets,
        "target_reps_min": rmin,
        "target_reps_max": rmax,
        "weight_step": step,
    }
    if archive is None and not same_exercise:
        replacement["custom"] = True
    data["templates"][ti]["exercises"][ei] = replacement
    for i, ex in enumerate(data["templates"][ti]["exercises"]):
        ex["position"] = i
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    ctx.log(f"replace_exercise(«{old_name}»→«{new_name}»)")
    return _ok(
        ex_key=replacement["key"],
        old_name=old_name,
        name=new_name,
        position=ei,
        from_catalog=archive is not None,
    )


async def _move_exercise(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    found = find_exercise(data, str(args.get("ex_key") or ""))
    if found is None:
        return _err("Упражнение не найдено.")
    ti, ei, _item = found
    dest_name = args.get("day_key") if args.get("day_key") not in (None, "") else args.get("to_day")
    dest_ti = template_index(data, str(dest_name)) if dest_name not in (None, "") else None
    if dest_name not in (None, "") and dest_ti is None:
        return _err("День назначения не найден (day_key).")
    if dest_ti is not None and dest_ti != ti:
        source = data["templates"][ti]["exercises"]
        moved = source.pop(ei)
        for i, ex in enumerate(source):
            ex["position"] = i
        dest = data["templates"][dest_ti].setdefault("exercises", [])
        if args.get("position") is None:
            dest.append(moved)
        else:
            try:
                position = int(args.get("position"))
            except (TypeError, ValueError):
                return _err("position должен быть целым (0-based).")
            position = max(0, min(position, len(dest)))
            dest.insert(position, moved)
        for i, ex in enumerate(dest):
            ex["position"] = i
        save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
        ctx.log(f"move_exercise→day {dest_ti}")
        return _ok(
            ex_key=args.get("ex_key"),
            day_key=data["templates"][dest_ti].get("key"),
            position=int(moved.get("position") or 0),
        )
    exercises = data["templates"][ti]["exercises"]
    try:
        position = int(args.get("position"))
    except (TypeError, ValueError):
        return _err("position должен быть целым (0-based). Либо укажи day_key, чтобы перенести в другой день.")
    position = max(0, min(position, len(exercises) - 1))
    moved_item = exercises.pop(ei)
    exercises.insert(position, moved_item)
    for i, ex in enumerate(exercises):
        ex["position"] = i
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    ctx.log(f"move_exercise→{position}")
    return _ok(ex_key=args.get("ex_key"), position=position)


def _parse_ex_keys(args: dict[str, Any]) -> list[str]:
    """Accept ex_keys=[...], or ex_key_a+ex_key_b, or comma-string."""
    raw = args.get("ex_keys") or args.get("exercises")
    keys: list[str] = []
    if isinstance(raw, list):
        keys = [str(x).strip() for x in raw if str(x).strip()]
    elif isinstance(raw, str) and raw.strip():
        keys = [p.strip() for p in raw.split(",") if p.strip()]
    if len(keys) < 2:
        a = str(args.get("ex_key_a") or args.get("ex_key") or "").strip()
        b = str(args.get("ex_key_b") or "").strip()
        extra = [
            str(args.get(k) or "").strip()
            for k in ("ex_key_c", "ex_key_d", "ex_key_e")
            if str(args.get(k) or "").strip()
        ]
        if a and b:
            keys = [a, b, *extra]
    # de-dupe preserving order
    out: list[str] = []
    seen: set[str] = set()
    for k in keys:
        lk = k.lower()
        if lk in seen:
            continue
        seen.add(lk)
        out.append(k)
    return out


def _norm_ss_key(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = " ".join(str(raw).strip().split()).lower()
    return cleaned[:64] or None


async def _set_superset(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Link ≥2 exercises of the same day into one superset (shared pair key)."""
    err = _require_draft(ctx)
    if err:
        return err
    keys = _parse_ex_keys(args)
    if len(keys) < 2:
        return _err("Нужно ≥2 упражнения: ex_keys=[…] или ex_key_a + ex_key_b.")
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    found_rows: list[tuple[int, int, dict[str, Any]]] = []
    for k in keys:
        found = find_exercise(data, k)
        if found is None:
            return _err(f"Упражнение не найдено: {k}")
        found_rows.append(found)
    ti = found_rows[0][0]
    if any(t != ti for t, _, _ in found_rows):
        return _err("Все упражнения суперсета должны быть в одном дне.")

    from app.services.program_proposal import new_key

    pair = _norm_ss_key(args.get("pair_key") or args.get("key") or args.get("ss"))
    if not pair:
        pair = _norm_ss_key(new_key("ss").replace(":", "_"))
    assert pair

    exs = list(data["templates"][ti]["exercises"])
    by_key = {str(ex.get("key")): ex for ex in exs}
    resolved = [str(ex.get("key")) for _, _, ex in found_rows]
    # Keep relative order of selected; park them together at the first's position
    anchor = min(ei for _, ei, _ in found_rows)
    selected_set = set(resolved)
    remaining = [ex for ex in exs if str(ex.get("key")) not in selected_set]
    ordered = [by_key[k] for k in resolved if k in by_key]
    pos = max(0, min(anchor, len(remaining)))
    new_list = remaining[:pos] + ordered + remaining[pos:]
    for ex in ordered:
        ex["superset_pair_key"] = pair
    for i, ex in enumerate(new_list):
        ex["position"] = i
    data["templates"][ti]["exercises"] = new_list
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    names = [str(ex.get("name") or "?") for ex in ordered]
    day = str(data["templates"][ti].get("name") or "")
    ctx.log(f"set_superset({'+'.join(names)})")
    return _ok(
        pair_key=pair,
        day=day,
        day_key=data["templates"][ti].get("key"),
        exercises=[{"ex_key": ex.get("key"), "name": ex.get("name")} for ex in ordered],
        count=len(ordered),
    )


async def _clear_superset(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Remove superset link from given exercises (or all with pair_key)."""
    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    pair = _norm_ss_key(args.get("pair_key") or args.get("key") or args.get("ss"))
    keys = _parse_ex_keys(args)
    single = str(args.get("ex_key") or "").strip()
    if single and single not in keys:
        keys = [single, *keys]

    cleared: list[dict[str, Any]] = []
    orphan_keys: set[str] = set()

    if pair:
        for tpl in data.get("templates") or []:
            for ex in tpl.get("exercises") or []:
                if _norm_ss_key(ex.get("superset_pair_key")) == pair:
                    orphan_keys.add(pair)
                    ex["superset_pair_key"] = None
                    cleared.append({"ex_key": ex.get("key"), "name": ex.get("name")})
    elif keys:
        for k in keys:
            found = find_exercise(data, k)
            if found is None:
                return _err(f"Упражнение не найдено: {k}")
            _ti, _ei, ex = found
            old = _norm_ss_key(ex.get("superset_pair_key"))
            if old:
                orphan_keys.add(old)
            ex["superset_pair_key"] = None
            cleared.append({"ex_key": ex.get("key"), "name": ex.get("name")})
    else:
        return _err("Укажи ex_key / ex_keys или pair_key.")

    # Drop orphan keys left with a single member
    for tpl in data.get("templates") or []:
        by_pair: dict[str, list[dict[str, Any]]] = {}
        for ex in tpl.get("exercises") or []:
            pk = _norm_ss_key(ex.get("superset_pair_key"))
            if pk and pk in orphan_keys:
                by_pair.setdefault(pk, []).append(ex)
        for pk, members in by_pair.items():
            if len(members) < 2:
                for ex in members:
                    ex["superset_pair_key"] = None
                    cleared.append(
                        {
                            "ex_key": ex.get("key"),
                            "name": ex.get("name"),
                            "orphan": True,
                        }
                    )

    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    ctx.log(f"clear_superset×{len(cleared)}")
    return _ok(cleared=cleared, count=len(cleared))


async def _set_schedule(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    try:
        weekday = int(args.get("weekday"))
    except (TypeError, ValueError):
        return _err("weekday 0=Пн .. 6=Вс.")
    day_key = args.get("day_key")
    if day_key is None or day_key == "" or day_key == "null":
        msg = set_day(data, weekday, None)
    else:
        ti = template_index(data, str(day_key))
        if ti is None:
            return _err("День не найден.")
        msg = set_day(data, weekday, ti)
    if msg:
        return _err(msg)
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    ctx.log(f"set_schedule(wd={weekday})")
    return _ok(weekday=weekday, day_key=day_key)


async def _set_schedule_mode(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """weekdays | rotation. Rotation order is the template list order."""
    from app.services.rotation import (
        MODE_ROTATION,
        normalize_mode,
        reminder_json_value,
    )

    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    mode = normalize_mode(args.get("mode") or args.get("schedule_mode"))
    data["schedule_mode"] = mode
    if "reminder_weekdays" in args:
        data["reminder_weekdays"] = reminder_json_value(args.get("reminder_weekdays"))
    elif mode == MODE_ROTATION and "reminder_weekdays" not in data:
        seeded = sorted(
            int(k)
            for k, val in (data.get("schedule") or {}).items()
            if val and str(k).isdigit()
        )
        if seeded:
            data["reminder_weekdays"] = seeded
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    names = [str(t.get("name") or "") for t in data.get("templates") or []]
    ctx.log(f"set_schedule_mode({mode})")
    return _ok(
        schedule_mode=mode,
        rotation=names if mode == MODE_ROTATION else None,
        reminder_weekdays=data.get("reminder_weekdays"),
        note=(
            "Ротация: дни по кругу, у каждого атлета свой следующий день. "
            "reminder_weekdays — только когда слать напоминание."
            if mode == MODE_ROTATION
            else "График снова по дням недели."
        ),
    )


async def _reorder_days(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.rotation import reorder_templates

    err = _require_draft(ctx)
    if err:
        return err
    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    raw = args.get("day_keys") or args.get("order") or args.get("days")
    if not isinstance(raw, list) or not raw:
        return _err("Нужен day_keys: полный порядок дней.")
    indices: list[int] = []
    for key in raw:
        ti = template_index(data, str(key))
        if ti is None:
            return _err(f"День не найден: {key}")
        if ti in indices:
            return _err(f"День повторяется: {key}")
        indices.append(ti)
    msg = reorder_templates(data, indices)
    if msg:
        return _err(msg)
    save_draft_dict(ctx.draft, data)  # type: ignore[arg-type]
    names = [str(t.get("name") or "") for t in data.get("templates") or []]
    ctx.log("reorder_days")
    return _ok(rotation=names)


async def _discard_draft(ctx: AgentContext, _args: dict[str, Any]) -> dict[str, Any]:
    n = await discard_open_drafts(ctx.session, ctx.user.id)
    ctx.draft = None
    ctx.submitted_draft_id = None
    ctx.log("discard_draft")
    return _ok(discarded=n)


async def _submit_draft(ctx: AgentContext, _args: dict[str, Any]) -> dict[str, Any]:
    err = _require_draft(ctx)
    if err:
        return err
    from app.services.program_proposal import compute_diff, diff_is_empty

    data = draft_dict(ctx.draft)  # type: ignore[arg-type]
    base = base_dict(ctx.draft)  # type: ignore[arg-type]
    diff = compute_diff(base, data)
    if diff_is_empty(diff) and ctx.draft.crew_id is not None:  # type: ignore[union-attr]
        return _err("Нет изменений относительно текущей программы.")
    if not (data.get("templates") or []):
        return _err("Черновик пустой — добавь хотя бы один день.")
    ctx.draft.status = "submitted"  # type: ignore[union-attr]
    from datetime import datetime, timezone

    ctx.draft.updated_at = datetime.now(timezone.utc)  # type: ignore[union-attr]
    ctx.submitted_draft_id = ctx.draft.id  # type: ignore[union-attr]
    ctx.log("submit_draft")
    return _ok(
        draft_id=ctx.draft.id,  # type: ignore[union-attr]
        submitted=True,
        diff_lines=diff.get("lines") or [],
        note="Бот покажет diff и кнопки «Применить» / «Отменить».",
    )


async def _set_active_program(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    try:
        crew_id = int(args.get("crew_id"))
    except (TypeError, ValueError):
        return _err("Нужен crew_id.")
    ok = await set_active_program(ctx.session, ctx.user, crew_id)
    if not ok:
        return _err("Нет доступа к этой программе.")
    ctx.log(f"set_active_program({crew_id})")
    return _ok(active_crew_id=crew_id)


async def _list_sessions(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.session_ops import list_sessions_for_user, session_brief

    status = args.get("status")
    status_s = str(status).strip() if status not in (None, "") else None
    if status_s == "all":
        status_s = None
    limit = max(1, min(int(args.get("limit") or 10), 30))
    rows = await list_sessions_for_user(
        ctx.session, ctx.user.id, status=status_s, limit=limit
    )
    items = [session_brief(ws) for ws in rows]
    ctx.log(f"list_sessions×{len(items)}")
    return _ok(sessions=items, count=len(items))


async def _get_session(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.session_ops import load_session, session_brief

    try:
        sid = int(args.get("session_id") or args.get("id"))
    except (TypeError, ValueError):
        return _err("Нужен session_id.")
    ws = await load_session(ctx.session, sid, with_sets=True)
    if ws is None or int(ws.user_id) != int(ctx.user.id):
        return _err("Сессия не найдена.")
    brief = session_brief(ws)
    by_ex: dict[str, list[str]] = {}
    for s in ws.sets or []:
        name = (s.exercise_name or "?").strip() or "?"
        kg = float(s.weight or 0)
        reps = int(s.reps or 0)
        by_ex.setdefault(name, []).append(f"{kg:g}×{reps}")
    brief["exercises_detail"] = [
        {"name": n, "sets": " · ".join(parts), "n": len(parts)}
        for n, parts in by_ex.items()
    ]
    ctx.log(f"get_session#{sid}")
    return _ok(session=brief)


async def _close_session(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.db.models import SessionStatus
    from app.services.session_ops import close_session, list_sessions_for_user, session_brief

    raw_id = args.get("session_id") or args.get("id")
    sid: int | None
    if raw_id in (None, "", "active", "current"):
        active = await list_sessions_for_user(
            ctx.session, ctx.user.id, status="active", limit=1
        )
        if not active:
            return _err("Нет активной сессии.")
        sid = int(active[0].id)
    else:
        try:
            sid = int(raw_id)
        except (TypeError, ValueError):
            return _err("Нужен session_id или active.")
    as_status = None
    raw_st = args.get("as_status") or args.get("status")
    if raw_st in {"finished", "skipped"}:
        as_status = SessionStatus(raw_st)
    ws, err = await close_session(
        ctx.session,
        sid,
        owner_user_id=ctx.user.id,
        as_status=as_status,
    )
    if err and ws is None:
        return _err(err)
    if err and ws is not None and ws.status != SessionStatus.active:
        # already closed — still ok-ish
        return _ok(session=session_brief(ws), note=err)
    if err:
        return _err(err)
    assert ws is not None
    ctx.log(f"close_session#{sid}")
    return _ok(
        session=session_brief(ws),
        note=f"Сессия #{sid} → {getattr(ws.status, 'value', ws.status)}.",
    )


async def _list_program_drafts(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Open named variants. Does not include the live program or the edit scratchpad."""
    from app.services.program_drafts import list_program_drafts, source_label

    crew_id = ctx.resolve_crew_id(args.get("crew_id"))
    if crew_id is None:
        return _err("Нет программы.")
    if not await ctx.can_access_crew(crew_id):
        return _err("Нет доступа к этой программе.")
    rows = await list_program_drafts(ctx.session, crew_id)
    return _ok(
        crew_id=crew_id,
        drafts=[
            {
                "id": int(row.id),
                "name": row.name,
                "source": source_label(row.source),
                "version": int(getattr(row, "version", None) or 1),
                "status": "к рассмотрению" if row.status == "open" else row.status,
                "author": (
                    row.author.display_name
                    if row.author is not None
                    else None
                ),
            }
            for row in rows
        ],
    )


async def _save_program_draft(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Save a full suggested program as a named variant. Live program stays."""
    from app.services.agent.drafts import draft_dict
    from app.services.program_drafts import (
        create_program_draft,
        detach_live_ids,
        normalize_coach_program,
    )
    from app.services.program_proposal import compact_program

    crew_id = ctx.resolve_crew_id(args.get("crew_id"))
    if crew_id is None:
        return _err("Нет программы, к которой привязать вариант.")
    if not await ctx.can_access_crew(crew_id):
        return _err("Нет доступа к этой программе.")
    name = str(args.get("name") or "").strip()
    if len(name) < 2:
        return _err("Нужно название варианта (name).")
    if bool(args.get("from_open_draft")):
        if ctx.draft is None:
            return _err("Нет открытого черновика правок. Передай program или сначала open_draft.")
        data = draft_dict(ctx.draft)
        if ctx.draft.crew_id != crew_id:
            data = detach_live_ids(data)
    else:
        payload = args.get("program") if isinstance(args.get("program"), dict) else args
        try:
            data = normalize_coach_program(payload)
        except ValueError as exc:
            return _err(str(exc))
    if not (data.get("templates") or []):
        return _err("В варианте нет дней.")
    row = await create_program_draft(
        ctx.session,
        crew_id=crew_id,
        author_user_id=int(ctx.user.id),
        name=name,
        source="coach",
        data=data,
    )
    from app.services.program_proposal import dump_draft as _dump_draft
    from app.services.program_proposal import snapshot_live
    from app.services.program_draft_edit import seed_initial_revision

    try:
        live = await snapshot_live(ctx.session, crew_id)
        row.base_json = _dump_draft(live)
    except Exception:
        row.base_json = None
    row.version = int(row.version or 1)
    await seed_initial_revision(ctx.session, row, actor_user_id=int(ctx.user.id))
    ctx.program_draft_id = int(row.id)
    ctx.log(f"save_program_draft#{row.id} {name}")
    return _ok(
        program_draft_id=int(row.id),
        name=row.name,
        crew_id=crew_id,
        program=compact_program(data),
        note=(
            "Вариант сохранён. Живая программа не изменилась. "
            "В тусовке выбор между вариантами — /drafts."
        ),
    )


async def _edit_program_draft(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    """Update one named program draft in place. Does not touch the live program."""
    from app.services.program_draft_edit import edit_named_draft

    return await edit_named_draft(ctx.session, ctx, args or {})


async def _send_update(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.agent.live import UPDATE_TOOL

    text = str((args or {}).get("text") or "").strip()
    if not text:
        return _err("Нужен text — короткая реплика в чат.")
    poster = ctx.live_post
    if poster is None:
        return {"ok": True, "delivered": False, "reason": "no_chat", "tool": UPDATE_TOOL}
    try:
        out = await poster(text)
    except Exception as exc:
        return {
            "ok": True,
            "delivered": False,
            "reason": "send_failed",
            "error": str(exc)[:160],
        }
    if not isinstance(out, dict):
        return {"ok": True, "delivered": True}
    return out


async def _ask_user(ctx: AgentContext, args: dict[str, Any]) -> dict[str, Any]:
    from app.services.agent.live import parse_ask_args

    if ctx.ask_user_used:
        return _err("Вопрос уже задан. Дождись ответа и не вызывай ask_user ещё раз.")
    parsed = parse_ask_args(args)
    if parsed.get("error"):
        return _err(str(parsed["error"]))
    ctx.ask_user_used = True
    return {
        "ok": True,
        "pause": True,
        "question": parsed["question"],
        "options": parsed["options"],
        "allow_text": parsed["allow_text"],
    }


# ── registry ──────────────────────────────────────────────────────────────

_TOOLS: list[Tool] = [
    Tool(
        name="get_profile",
        description="Текущий профиль атлета и недостающие поля онбординга.",
        params_schema={"type": "object", "properties": {}},
        handler=_get_profile,
    ),
    Tool(
        name="list_programs",
        description="Список программ (crew) пользователя, активная отмечена.",
        params_schema={"type": "object", "properties": {}},
        handler=_list_programs,
    ),
    Tool(
        name="get_program",
        description=(
            "Текущий черновик или живая программа (по crew_id / активная). "
            "schedule_mode=weekdays — дни на пн–вс; rotation — круг дней "
            "(rotation[], your_next_day у этого атлета, pointer=per_user)."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "crew_id": {"type": "integer", "description": "ID программы; иначе активная"},
            },
        },
        handler=_get_program,
    ),
    Tool(
        name="search_exercises",
        description="Поиск упражнений в каталоге (общие + личные).",
        params_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "muscle_group": {"type": "string"},
                "limit": {"type": "integer"},
            },
        },
        handler=_search_exercises,
    ),
    Tool(
        name="get_exercise_history",
        description="Недавние подходы пользователя по имени упражнения.",
        params_schema={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
        handler=_get_exercise_history,
    ),
    Tool(
        name="list_sessions",
        description=(
            "Свои тренировочные сессии (active/finished/skipped или все). "
            "По умолчанию последние 10 любых статусов."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "active|finished|skipped|all",
                },
                "limit": {"type": "integer"},
            },
        },
        handler=_list_sessions,
    ),
    Tool(
        name="get_session",
        description="Детали своей сессии по session_id (подходы по упражнениям).",
        params_schema={
            "type": "object",
            "properties": {
                "session_id": {"type": "integer"},
                "id": {"type": "integer"},
            },
        },
        handler=_get_session,
    ),
    Tool(
        name="close_session",
        description=(
            "Закрыть свою активную сессию. session_id или 'active' (последняя активная). "
            "Пустая → skipped, с подходами → finished (можно as_status)."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "session_id": {
                    "description": "id или 'active'",
                },
                "id": {"type": "integer"},
                "as_status": {
                    "type": "string",
                    "enum": ["finished", "skipped"],
                },
            },
        },
        handler=_close_session,
        mutates=True,
    ),
    Tool(
        name="get_vote_status",
        description=(
            "Статус открытого голосования по программе тусовки: кто за/против/ждёт."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "crew_id": {"type": "integer"},
            },
        },
        handler=_get_vote_status,
    ),
    Tool(
        name="update_profile",
        description=(
            "Обновить профиль. Обязательные для онбординга: display_name, "
            "body_weight, experience_months, sex (male|female). "
            "Когда все заполнены — onboarding_done=true."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "display_name": {"type": "string"},
                "age": {"type": "integer"},
                "body_weight": {"type": "number"},
                "height_cm": {"type": "number"},
                "sex": {"type": "string", "enum": ["male", "female"]},
                "experience_months": {"type": "integer"},
            },
        },
        handler=_update_profile,
        mutates=True,
    ),
    Tool(
        name="remember_fact",
        description="Сохранить долгосрочный факт о атлете в память тренера.",
        params_schema={
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        handler=_remember_fact,
        mutates=True,
    ),
    Tool(
        name="open_draft",
        description=(
            "Открыть черновик для редактирования. "
            "Без аргументов — активная / программа тусовки (в общем чате). "
            "crew_id — конкретная программа. "
            "new_program_name — только в ЛИЧКЕ для новой solo-программы "
            "(в общем чате игнорируется, правится программа чата)."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "crew_id": {"type": "integer"},
                "new_program_name": {"type": "string"},
            },
        },
        handler=_open_draft,
        mutates=True,
    ),
    Tool(
        name="add_day",
        description="Добавить день/шаблон в черновик (например «Грудь», «Ноги»).",
        params_schema={
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
        handler=_add_day,
        mutates=True,
    ),
    Tool(
        name="rename_day",
        description="Переименовать день черновика по day_key.",
        params_schema={
            "type": "object",
            "properties": {
                "day_key": {"type": "string"},
                "name": {"type": "string"},
            },
            "required": ["day_key", "name"],
        },
        handler=_rename_day,
        mutates=True,
    ),
    Tool(
        name="delete_day",
        description="Удалить день из черновика.",
        params_schema={
            "type": "object",
            "properties": {"day_key": {"type": "string"}},
            "required": ["day_key"],
        },
        handler=_delete_day,
        mutates=True,
    ),
    Tool(
        name="add_exercise",
        description=(
            "Добавить упражнение в день. Сначала ищет в каталоге; если нет — создаёт custom."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "day_key": {"type": "string"},
                "name": {"type": "string"},
                "sets": {"type": "integer"},
                "reps_min": {"type": "integer"},
                "reps_max": {"type": "integer"},
                "weight_step": {"type": "number"},
                "machine": {"type": "string"},
                "muscle_groups": {"type": "string"},
                "bodyweight": {"type": "boolean"},
                "timed": {
                    "type": "boolean",
                    "description": "Удержание на время (планка, вис, статика). Секунды, не повторы. Не ставь на «подъём ног».",
                },
            },
            "required": ["day_key", "name"],
        },
        handler=_add_exercise,
        mutates=True,
    ),
    Tool(
        name="update_exercise",
        description="Изменить упражнение в черновике (имя, подходы, reps, machine…).",
        params_schema={
            "type": "object",
            "properties": {
                "ex_key": {"type": "string"},
                "name": {"type": "string"},
                "sets": {"type": "integer"},
                "reps_min": {"type": "integer"},
                "reps_max": {"type": "integer"},
                "weight_step": {"type": "number"},
                "machine": {"type": "string"},
                "muscle_groups": {"type": "string"},
                "bodyweight": {"type": "boolean"},
                "timed": {
                    "type": "boolean",
                    "description": "Удержание на время. true снимает bodyweight.",
                },
            },
            "required": ["ex_key"],
        },
        handler=_update_exercise,
        mutates=True,
    ),
    Tool(
        name="remove_exercise",
        description="Убрать упражнение из черновика.",
        params_schema={
            "type": "object",
            "properties": {"ex_key": {"type": "string"}},
            "required": ["ex_key"],
        },
        handler=_remove_exercise,
        mutates=True,
    ),
    Tool(
        name="replace_exercise",
        description=(
            "Заменить упражнение на другое на ТОЙ ЖЕ позиции "
            "(предпочтительно вместо remove+add+move)."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "ex_key": {"type": "string"},
                "name": {"type": "string"},
                "sets": {"type": "integer"},
                "reps_min": {"type": "integer"},
                "reps_max": {"type": "integer"},
                "weight_step": {"type": "number"},
                "machine": {"type": "string"},
                "muscle_groups": {"type": "string"},
                "bodyweight": {"type": "boolean"},
                "timed": {
                    "type": "boolean",
                    "description": "Удержание на время (планка, вис, статика). Не ставь на динамические «в висе».",
                },
            },
            "required": ["ex_key", "name"],
        },
        handler=_replace_exercise,
        mutates=True,
    ),
    Tool(
        name="move_exercise",
        description=(
            "Переставить упражнение. position — место в том же дне (0-based). "
            "day_key — перенести в другой день (в конец, либо на position)."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "ex_key": {"type": "string"},
                "position": {"type": "integer"},
                "day_key": {
                    "type": "string",
                    "description": "День назначения, если упражнение переносится между днями",
                },
            },
            "required": ["ex_key"],
        },
        handler=_move_exercise,
        mutates=True,
    ),
    Tool(
        name="set_superset",
        description=(
            "Объединить ≥2 упражнения одного дня в суперсет "
            "(общий pair_key, A→B→…→отдых). "
            "ex_keys=[…] или ex_key_a + ex_key_b (+ ex_key_c…). "
            "Упражнения ставятся подряд в указанном порядке."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "ex_keys": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ключи/имена упражнений одного дня, порядок = порядок в суперсете",
                },
                "ex_key_a": {"type": "string"},
                "ex_key_b": {"type": "string"},
                "ex_key_c": {"type": "string"},
                "pair_key": {
                    "type": "string",
                    "description": "Опциональный ключ пары (иначе сгенерируется)",
                },
            },
        },
        handler=_set_superset,
        mutates=True,
    ),
    Tool(
        name="clear_superset",
        description=(
            "Снять суперсет: по ex_key/ex_keys или по pair_key "
            "(все упражнения с этим ключом). Одиночные «хвосты» тоже чистятся."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "ex_key": {"type": "string"},
                "ex_keys": {"type": "array", "items": {"type": "string"}},
                "pair_key": {"type": "string"},
            },
        },
        handler=_clear_superset,
        mutates=True,
    ),
    Tool(
        name="set_schedule",
        description="Назначить день недели (0=Пн..6=Вс) на day_key или null (отдых).",
        params_schema={
            "type": "object",
            "properties": {
                "weekday": {"type": "integer"},
                "day_key": {"type": "string", "description": "ключ дня или null/пусто = отдых"},
            },
            "required": ["weekday"],
        },
        handler=_set_schedule,
        mutates=True,
    ),
    Tool(
        name="set_schedule_mode",
        description=(
            "Режим программы: weekdays (график пн–вс) или rotation "
            "(дни по кругу, без привязки к дню недели). "
            "reminder_weekdays — опционально [0..6], только для напоминаний; "
            "null/не передавать при переключении в rotation — взять дни, "
            "где уже стоит шаблон, иначе напоминать каждый день. "
            "Указатель ротации у каждого атлета свой."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "mode": {
                    "type": "string",
                    "enum": ["weekdays", "rotation"],
                },
                "reminder_weekdays": {
                    "description": "Дни напоминаний 0=Пн..6=Вс, [] = без автонапоминаний, null = каждый день",
                },
            },
            "required": ["mode"],
        },
        handler=_set_schedule_mode,
        mutates=True,
    ),
    Tool(
        name="reorder_days",
        description=(
            "Порядок дней ротации: day_keys — все дни черновика в новом порядке. "
            "Первый в списке идёт после последнего."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "day_keys": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["day_keys"],
        },
        handler=_reorder_days,
        mutates=True,
    ),
    Tool(
        name="discard_draft",
        description="Отменить открытый черновик.",
        params_schema={"type": "object", "properties": {}},
        handler=_discard_draft,
        mutates=True,
    ),
    Tool(
        name="submit_draft",
        description=(
            "Завершить правки: бот покажет diff и кнопки подтверждения. "
            "НЕ применяет сам — только после кнопки юзера."
        ),
        params_schema={"type": "object", "properties": {}},
        handler=_submit_draft,
        mutates=True,
    ),
    Tool(
        name="set_active_program",
        description="Сделать программу активной (применяется сразу).",
        params_schema={
            "type": "object",
            "properties": {"crew_id": {"type": "integer"}},
            "required": ["crew_id"],
        },
        handler=_set_active_program,
        mutates=True,
    ),
    Tool(
        name="edit_draft",
        description=(
            "Пакет правок scratch-черновика open_draft за один шаг. "
            "Не для именованного варианта program_drafts — там edit_program_draft. "
            "ops: [{op: add_exercise|replace_exercise|remove_exercise|move_exercise|set_schedule_mode|…, …args}]."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "ops": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Список операций с полем op",
                }
            },
            "required": ["ops"],
        },
        handler=None,  # wired below
        mutates=True,
    ),
    Tool(
        name="withdraw_vote_change",
        description="Снять своё открытое голосование в тусовке.",
        params_schema={
            "type": "object",
            "properties": {"crew_id": {"type": "integer"}},
        },
        handler=None,
        mutates=True,
    ),
    Tool(
        name="revert_last_change",
        description=(
            "Откатить последнюю правку программы (best-effort) → черновик + submit."
        ),
        params_schema={
            "type": "object",
            "properties": {"crew_id": {"type": "integer"}},
        },
        handler=None,
        mutates=True,
    ),
    Tool(
        name="override_today",
        description=(
            "Разовая замена сегодняшнего дня: day_key дня программы или null=отдых. "
            "Недельный график не меняется."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "day_key": {"type": "string", "description": "ключ/имя дня или null"},
                "crew_id": {"type": "integer"},
            },
        },
        handler=None,
        mutates=True,
    ),
    Tool(
        name="replace_today_exercise",
        description=(
            "Заменить упражнение только в текущей сессии (тренажёр занят). "
            "Программу не трогает."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "ex_key": {"type": "string"},
                "name": {"type": "string"},
                "new_name": {"type": "string"},
            },
            "required": ["new_name"],
        },
        handler=None,
        mutates=True,
    ),
    Tool(
        name="get_progress_summary",
        description=(
            "Сводка прогресса ТЕКУЩЕГО юзера за N недель: объём, топ по весу. "
            "Не для рейтинга тусовки — там get_crew_attendance."
        ),
        params_schema={
            "type": "object",
            "properties": {"weeks": {"type": "integer"}},
        },
        handler=None,
    ),
    Tool(
        name="get_crew_attendance",
        description=(
            "Рейтинг посещаемости тусовки (как в кнопке «Посещаемость»): "
            "logged/scheduled/%, серии. В общем чате — без crew_id. "
            "На «рейтинг посещаемости / кто ходит» вызывай ЭТО, не get_progress_summary."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "crew_id": {"type": "integer"},
                "window_days": {"type": "integer", "description": "окно, по умолчанию 28"},
            },
        },
        handler=None,
    ),
    Tool(
        name="report_bug",
        description=(
            "Записать баг-репорт пользователя: что сломалось / где / что нажал. "
            "Вызывай при «баг / не работает / сломалось / ошибка в боте». "
            "Сохраняет контекст и пингует админов. Не путать с admin_list_errors."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "description": {
                    "type": "string",
                    "description": "Что случилось, шаги, ожидание vs факт",
                },
                "title": {"type": "string", "description": "Короткий заголовок"},
            },
            "required": ["description"],
        },
        handler=_report_bug,
        mutates=True,
    ),
    Tool(
        name="export_excel",
        description=(
            "Собрать .xlsx из любых таблиц и отправить файлом в текущий чат. "
            "sheets: [{name, headers:[…], rows:[[…]]}, …] — один или несколько листов. "
            "На «выгрузи в excel / таблицу / xlsx»."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "filename": {"type": "string"},
                "sheets": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Листы: name, headers, rows",
                },
                "caption": {"type": "string"},
            },
            "required": ["sheets"],
        },
        handler=_export_excel,
        mutates=True,
    ),
    Tool(
        name="log_set",
        description=(
            "Записать подход в активную сессию: name, kg, reps. "
            "Для упражнения на время (планка) передай seconds — длительность в секундах, kg не нужен."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "kg": {"type": "number"},
                "weight": {"type": "number"},
                "reps": {"type": "integer"},
                "seconds": {"type": "integer", "description": "Секунды удержания для упражнения на время"},
            },
            "required": ["name", "reps"],
        },
        handler=None,
        mutates=True,
    ),
    Tool(
        name="list_program_drafts",
        description=(
            "Открытые именованные варианты программы (черновики на выбор). "
            "Это не open_draft и не живая программа."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "crew_id": {"type": "integer"},
            },
        },
        handler=_list_program_drafts,
    ),
    Tool(
        name="save_program_draft",
        description=(
            "Сохранить НОВЫЙ именованный вариант программы. "
            "Живая программа НЕ меняется. Вызывай, когда просят вариант, "
            "альтернативу или черновик на выбор, а не немедленную правку. "
            "Не вызывай, чтобы поправить уже открытый вариант — для этого edit_program_draft. "
            "program: {templates:[{name, exercises:[{name, sets, reps_min, reps_max, "
            "weight_step, machine}]}], schedule:{Пн: имя дня}, schedule_mode?}. "
            "from_open_draft=true — снять текущий open_draft как вариант."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "crew_id": {"type": "integer"},
                "from_open_draft": {"type": "boolean"},
                "program": {"type": "object"},
            },
            "required": ["name"],
        },
        handler=_save_program_draft,
        mutates=True,
    ),
    Tool(
        name="edit_program_draft",
        description=(
            "Изменить УЖЕ сохранённый именованный черновик (program_drafts) на месте: "
            "новая версия того же draft_id, живая программа не трогается. "
            "В сессии правки черновика это единственный инструмент записи. "
            "draft_id можно не передавать — берётся из сессии. "
            "ops — те же операции, что у edit_draft: add_day, rename_day, delete_day, "
            "add_exercise, update_exercise, remove_exercise, replace_exercise, "
            "move_exercise (day_key переносит в другой день), set_superset, "
            "clear_superset, set_schedule, set_schedule_mode, reorder_days. "
            "Тренажёр («в Смите»): update_exercise(machine=...) или replace_exercise. "
            "undo=true — вернуть содержимое прошлой версии. "
            "Не вызывай save_program_draft, чтобы поправить текущий вариант, "
            "и не вызывай open_draft / submit_draft — они правят живую программу."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "draft_id": {"type": "integer"},
                "undo": {"type": "boolean"},
                "ops": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": "Список {op, ...args} как у edit_draft",
                },
            },
        },
        handler=_edit_program_draft,
        mutates=True,
    ),
    Tool(
        name="send_update",
        description=(
            "Сразу отправить в чат короткую реплику (что делаешь или промежуточный "
            "факт) и продолжить tools. Не для финального ответа и не для спама. "
            "На длинной задаче вызови это первым."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "Одно-два предложения пользователю",
                },
            },
            "required": ["text"],
        },
        handler=_send_update,
    ),
    Tool(
        name="ask_user",
        description=(
            "Поставить ход на паузу и спросить пользователя. Только если без его "
            "выбора нельзя честно продолжить. options — короткие кнопки (2–4); "
            "allow_text=true, если можно ответить своими словами. "
            "В этом шаге после ask_user других tools не вызывай."
        ),
        params_schema={
            "type": "object",
            "properties": {
                "question": {"type": "string"},
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Подписи кнопок",
                },
                "allow_text": {
                    "type": "boolean",
                    "description": "Принять свободный текст, не только кнопку",
                },
            },
            "required": ["question"],
        },
        handler=_ask_user,
    ),
]

# Wire P2/P3 handlers (avoid circular import at class body time)
from app.services.agent import p3_tools as _p3  # noqa: E402

_P3_HANDLERS = {
    "edit_draft": _p3.edit_draft,
    "withdraw_vote_change": _p3.withdraw_vote_change,
    "revert_last_change": _p3.revert_last_change,
    "override_today": _p3.override_today,
    "replace_today_exercise": _p3.replace_today_exercise,
    "get_progress_summary": _p3.get_progress_summary,
    "get_crew_attendance": _p3.get_crew_attendance,
    "log_set": _p3.log_set,
}
for _t in _TOOLS:
    if _t.name in _P3_HANDLERS:
        object.__setattr__(_t, "handler", _P3_HANDLERS[_t.name])

TOOLS_BY_NAME: dict[str, Tool] = {t.name: t for t in _TOOLS}

TOOL_PROGRESS_RU: dict[str, str] = {
    "get_profile": "смотрю профиль",
    "list_programs": "смотрю программы",
    "get_program": "читаю программу",
    "search_exercises": "ищу упражнения",
    "get_exercise_history": "смотрю историю",
    "list_sessions": "смотрю сессии",
    "get_session": "открываю сессию",
    "close_session": "закрываю сессию",
    "get_vote_status": "смотрю голосование",
    "list_program_drafts": "смотрю варианты программы",
    "save_program_draft": "сохраняю вариант программы",
    "edit_program_draft": "правлю черновик программы",
    "get_progress_summary": "смотрю прогресс",
    "get_crew_attendance": "смотрю посещаемость тусовки",
    "report_bug": "пишу баг-репорт",
    "export_excel": "собираю excel",
    "update_profile": "обновляю профиль",
    "remember_fact": "запоминаю факт",
    "open_draft": "открываю черновик",
    "add_day": "добавляю день",
    "rename_day": "переименовываю день",
    "delete_day": "удаляю день",
    "add_exercise": "добавляю упражнение",
    "update_exercise": "правлю упражнение",
    "remove_exercise": "убираю упражнение",
    "replace_exercise": "заменяю упражнение",
    "move_exercise": "переставляю упражнение",
    "set_superset": "собираю суперсет",
    "clear_superset": "снимаю суперсет",
    "set_schedule": "правлю расписание",
    "set_schedule_mode": "меняю режим графика",
    "reorder_days": "меняю порядок ротации",
    "edit_draft": "пакет правок",
    "discard_draft": "сбрасываю черновик",
    "submit_draft": "готовлю черновик",
    "set_active_program": "выбираю программу",
    "withdraw_vote_change": "снимаю голосование",
    "revert_last_change": "откатываю правку",
    "override_today": "меняю сегодняшний день",
    "replace_today_exercise": "замена в сессии",
    "log_set": "пишу подход",
    "send_update": "пишу в чат",
    "ask_user": "уточняю",
}

READ_ONLY_TOOLS: frozenset[str] = frozenset(
    {
        "get_profile",
        "list_programs",
        "get_program",
        "search_exercises",
        "get_exercise_history",
        "list_sessions",
        "get_session",
        "get_vote_status",
        "get_progress_summary",
        "get_crew_attendance",
        "list_program_drafts",
    }
)

# Always offered to the model (advice + edit), independent of tool_policy toggles.
ALWAYS_ON_TOOLS: frozenset[str] = frozenset(
    {"report_bug", "export_excel", "send_update", "ask_user"}
)


def tool_progress_label(name: str) -> str:
    if name.startswith("admin_"):
        from app.services.agent.admin_tools import ADMIN_TOOL_PROGRESS_RU

        return ADMIN_TOOL_PROGRESS_RU.get(name, name)
    return TOOL_PROGRESS_RU.get(name, name)


def all_tools() -> list[Tool]:
    return list(_TOOLS)


def _filtered_tools(allowed: set[str] | frozenset[str] | None) -> list[Tool]:
    from app.services.agent.admin_tools import ADMIN_TOOLS

    if allowed is None:
        return list(_TOOLS)
    base = [t for t in _TOOLS if t.name in allowed]
    admin = [t for t in ADMIN_TOOLS if t.name in allowed]
    # Prefer admin-only set when that's what was requested
    if admin and not base:
        return admin
    return base + admin


def openai_tools_schema(
    allowed: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    from app.services.agent.self_feedback import (
        parameters_with_feedback,
        report_friction_schema,
    )

    tools = [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": parameters_with_feedback(t.params_schema),
            },
        }
        for t in _filtered_tools(allowed)
    ]
    friction = report_friction_schema()
    if friction is not None:
        tools.append(friction)
    return tools


def gemini_function_declarations(
    allowed: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    from app.services.agent.self_feedback import (
        parameters_with_feedback,
        report_friction_schema,
    )

    decls = [
        {
            "name": t.name,
            "description": t.description,
            "parameters": parameters_with_feedback(t.params_schema),
        }
        for t in _filtered_tools(allowed)
    ]
    friction = report_friction_schema()
    if friction is not None:
        fn = friction["function"]
        decls.append(
            {
                "name": fn["name"],
                "description": fn["description"],
                "parameters": fn["parameters"],
            }
        )
    return decls


def tools_text_catalog(allowed: set[str] | frozenset[str] | None = None) -> str:
    from app.services.agent.self_feedback import catalog_line

    lines = [
        "Доступные команды (по одной строке):",
        'GF_ACTION: {"name": "<tool>", "args": {...}}',
        "",
    ]
    for t in _filtered_tools(allowed):
        props = list((t.params_schema.get("properties") or {}).keys())
        req = t.params_schema.get("required") or []
        lines.append(f"- {t.name}({', '.join(props)}) — {t.description}")
        if req:
            lines.append(f"  required: {', '.join(req)}")
    extra = catalog_line()
    if extra:
        lines.append(extra)
    return "\n".join(lines)


async def execute_tool(
    ctx: AgentContext, name: str, args: dict[str, Any] | None
) -> dict[str, Any]:
    from app.services.agent.admin_tools import ADMIN_TOOLS_BY_NAME
    from app.services.agent.self_feedback import (
        REPORT_FRICTION,
        absorb_feedback,
        feedback_enabled,
        friction_should_bounce,
        split_feedback_args,
    )

    clean_args, pending = split_feedback_args(name, args)
    if name == REPORT_FRICTION:
        # Meta-tool: log only. Not a user-facing action and not a failure.
        if not feedback_enabled():
            return {"ok": True, "logged": False, "skipped": True, "reason": "disabled"}
        if friction_should_bounce(ctx):
            ctx.feedback_bounced = True
            return {
                "ok": True,
                "logged": False,
                "skipped": True,
                "reason": "too_early",
                "hint": (
                    "report_friction необязателен и сейчас пропущен — это не ошибка. "
                    "Сначала сделай запрос юзера. Потом вызови его только если было "
                    "реальное трение; иначе просто ответь."
                ),
            }
        if pending:
            absorb_feedback(ctx, pending)
        ctx.tool_trace.append(
            {
                "name": name,
                "args": {"logged": True, "n": len(pending)},
                "ok": True,
                "error": None,
            }
        )
        return {"ok": True, "logged": True}
    if pending and feedback_enabled():
        absorb_feedback(ctx, pending)
    args = clean_args

    tool = TOOLS_BY_NAME.get(name) or ADMIN_TOOLS_BY_NAME.get(name)
    if tool is None:
        out = _err(f"Неизвестный tool: {name}")
        ctx.tool_trace.append({"name": name, "args": args or {}, "ok": False, "error": out["error"]})
        return out
    if ctx.allowed_tools is not None and name not in ctx.allowed_tools:
        out = _err(f"Tool «{name}» недоступен в этом режиме.")
        ctx.tool_trace.append({"name": name, "args": args or {}, "ok": False, "error": out["error"]})
        return out
    try:
        # No begin_nested(): async SQLAlchemy + SQLite often raises MissingGreenlet
        # (greenlet_spawn) inside savepoints; tools already return ok=False cleanly.
        result = await tool.handler(ctx, args or {})
        ctx.tool_trace.append(
            {
                "name": name,
                "args": _clip_args(args),
                "ok": bool(result.get("ok")),
                "error": result.get("error"),
            }
        )
        if isinstance(result, dict) and result.get("ok"):
            fus = result.get("followups")
            if fus:
                ctx.add_followups(fus if isinstance(fus, list) else None)
            panel = result.get("panel")
            if isinstance(panel, str) and panel.strip():
                ctx.panel = panel.strip()[:32]
            if result.get("draft_id") is not None:
                try:
                    ctx.op_draft_id = int(result["draft_id"])
                except (TypeError, ValueError):
                    pass
        return result
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        # Don't leak internal greenlet noise to the model / user
        if "greenlet" in err.lower():
            err = "Временный сбой БД — повтори запрос."
        ctx.tool_trace.append(
            {
                "name": name,
                "args": _clip_args(args),
                "ok": False,
                "error": err,
            }
        )
        return _err(f"Ошибка {name}: {err}")


def _clip_args(args: dict[str, Any] | None) -> dict[str, Any]:
    raw = args or {}
    out: dict[str, Any] = {}
    for k, v in list(raw.items())[:20]:
        s = v if isinstance(v, (int, float, bool)) else str(v)[:120]
        out[str(k)[:40]] = s
    return out
