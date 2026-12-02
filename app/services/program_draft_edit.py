"""Edit a named program draft from the group chat or a DM.

The live program is still edited with open_draft → submit_draft.
A named variant (program_drafts) stays one row: each chat edit writes a new
revision, bumps the version, and the same Telegram card is updated in place.

Ops are not a second mutator. edit_program_draft runs the same handlers as
edit_draft (add/remove/replace/move/schedule_mode/…) against a scratch copy
of the named draft, then stores the result.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import ui_copy as ui
from app.db.models import (
    ProgramChoiceVote,
    ProgramDraft,
    ProgramDraftRevision,
    ProgramDraftSession,
    User,
)
from app.services.program_drafts import (
    OPEN_DRAFT,
    cast_choice_ballot,
    finalize_choice_vote,
    get_program_draft,
    parse_options,
    status_label,
)
from app.services.program_proposal import compute_diff, dump_draft, parse_draft

logger = logging.getLogger("gymflex.draft_edit")

EDIT_SESSION_TTL = timedelta(minutes=30)

_APPROVAL_RE = re.compile(
    r"(?is)^\s*(?:"
    r"остальн\w*\s+(?:да|ок(?:ей)?|хорошо|норм|годится)|"
    r"вс[её]\s+(?:остальн\w*\s+)?(?:да|ок(?:ей)?|хорошо|норм)|"
    r"да|ок(?:ей)?|хорошо|согласен|согласна|принимаю|годится|норм|"
    r"можно\s+так|оставь(?:\s+так)?|оставить\s+так|го"
    r")\s*[.!]?\s*$"
)
_APPROVAL_TAIL_RE = re.compile(
    r"(?i)(?:^|[.!;,]\s*|\s)остальн\w*\s+(?:да|ок(?:ей)?|хорошо|норм|годится)\s*[.!]?\s*$"
)
_DRAFT_EDIT_EXTRA_RE = re.compile(
    r"(?i)(не\s+надо|минус|смит\w*|smith|вольн\w*|свободн\w*\s+гриф)"
)

_locks: dict[int, asyncio.Lock] = {}
_locks_guard = asyncio.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _norm(value: object) -> str:
    return " ".join(str(value or "").casefold().replace("ё", "е").split())


def looks_like_draft_edit(text: str | None) -> bool:
    """True when a chat line is asking to change a draft, not just chatting."""
    raw = text or ""
    if _DRAFT_EDIT_EXTRA_RE.search(raw):
        return True
    from app.services.agent.loop import _edit_intent

    return _edit_intent(raw)


def is_draft_approval(text: str | None) -> bool:
    """Short «остальное да» / «ок» — agreement, not an edit."""
    return bool(_APPROVAL_RE.match(text or ""))


def has_approval_tail(text: str | None) -> bool:
    """An edit that ends with «остальное да»."""
    raw = text or ""
    if is_draft_approval(raw):
        return False
    return bool(_APPROVAL_TAIL_RE.search(raw))


@dataclass(frozen=True)
class DraftMatch:
    draft_id: int
    via: str  # reply | mention | session


@dataclass(frozen=True)
class SessionView:
    draft_id: int
    thread_ids: frozenset[int]
    expires_at: datetime
    awaiting: bool
    active: bool = True


def match_draft_turn(
    *,
    text: str,
    reply_to_message_id: int | None,
    mentioned: bool,
    draft_message_ids: dict[int, int],
    latest_draft_id: int | None,
    sessions: list[SessionView],
    now: datetime,
    is_private: bool,
) -> DraftMatch | None:
    """Decide whether this message edits a named draft.

    A reply to the draft card always binds that draft.
    A reply into a live edit thread binds it until the TTL.
    An @mention binds the latest open card only when the text is an edit
    or a short approval. Plain group chatter returns None.
    """
    moment = _aware(now) or _now()
    reply_id = int(reply_to_message_id) if reply_to_message_id else None

    if reply_id is not None and reply_id in draft_message_ids:
        return DraftMatch(draft_id=int(draft_message_ids[reply_id]), via="reply")

    fresh_session: SessionView | None = None
    expired_hit = False
    for view in sessions:
        if not view.active:
            continue
        exp = _aware(view.expires_at)
        fresh = bool(exp and moment <= exp)
        if reply_id is not None and reply_id in view.thread_ids:
            if fresh:
                fresh_session = view
                break
            expired_hit = True
        elif (
            is_private
            and view.awaiting
            and fresh
            and fresh_session is None
        ):
            fresh_session = view

    if fresh_session is not None and (
        reply_id is None or reply_id in fresh_session.thread_ids or fresh_session.awaiting
    ):
        # A private awaiting session captures the next line. A group session
        # captures only a reply into the thread (handled above).
        if reply_id is not None and reply_id in fresh_session.thread_ids:
            return DraftMatch(draft_id=int(fresh_session.draft_id), via="session")
        if is_private and fresh_session.awaiting and reply_id is None:
            return DraftMatch(draft_id=int(fresh_session.draft_id), via="session")
        if is_private and fresh_session.awaiting:
            return DraftMatch(draft_id=int(fresh_session.draft_id), via="session")

    if expired_hit and not mentioned:
        return None

    if mentioned and latest_draft_id is not None:
        if looks_like_draft_edit(text) or is_draft_approval(text):
            return DraftMatch(draft_id=int(latest_draft_id), via="mention")
    return None


def summarize_edit_ops(ops: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """Short Russian line plus the names this edit touched (for conflicts)."""
    bits: list[str] = []
    touched: list[str] = []

    def remember(*values: object) -> None:
        for value in values:
            token = str(value or "").strip()
            if token and token not in touched:
                touched.append(token)

    for raw in ops:
        if not isinstance(raw, dict):
            continue
        op = str(raw.get("op") or raw.get("name") or "").strip()
        ex = str(raw.get("ex_key") or "").strip()
        new_name = str(raw.get("name") or "").strip()
        day = str(raw.get("day_key") or raw.get("to_day") or "").strip()
        machine = str(raw.get("machine") or "").strip()
        if op == "replace_exercise":
            remember(ex, new_name)
            bits.append(_replace_bit(ex or "упражнение", new_name or "другое"))
        elif op == "remove_exercise":
            remember(ex)
            bits.append(f"{ex or 'упражнение'} убрана")
        elif op == "add_exercise":
            remember(new_name, day)
            bits.append(f"{new_name or 'упражнение'} добавлено")
        elif op == "update_exercise":
            remember(ex, machine or None, new_name or None)
            if machine and _is_smith(machine):
                bits.append(f"{ex or 'упражнение'} → в Смите")
            elif machine:
                bits.append(f"{ex or 'упражнение'}: тренажёр {machine}")
            elif new_name:
                bits.append(_replace_bit(ex or "упражнение", new_name))
            elif any(k in raw for k in ("sets", "reps_min", "reps_max", "weight_step")):
                bits.append(f"{ex or 'упражнение'}: цели обновлены")
            else:
                bits.append(f"{ex or 'упражнение'} обновлено")
        elif op == "move_exercise" and day:
            remember(ex, day)
            bits.append(f"{ex or 'упражнение'} → день {day}")
        elif op == "rename_day":
            remember(day, new_name)
            bits.append(f"день {day or '?'} → {new_name or '?'}")
        elif op == "add_day":
            remember(new_name)
            bits.append(f"день {new_name or '?'} добавлен")
        elif op == "delete_day":
            remember(str(raw.get("day_key") or ""))
            bits.append(f"день {raw.get('day_key') or '?'} убран")
        elif op == "set_schedule_mode":
            mode = str(raw.get("mode") or raw.get("schedule_mode") or "").strip()
            remember("schedule_mode")
            bits.append(f"режим {mode or '?'}")
        elif op == "set_schedule":
            remember(day or str(raw.get("weekday") or ""))
            bits.append("график")
        elif op == "reorder_days":
            remember("rotation")
            bits.append("порядок дней")
        elif op:
            if ex:
                remember(ex)
            bits.append(op)
    line = "; ".join(bit for bit in bits if bit)
    return line, touched


def _is_smith(text: str) -> bool:
    folded = text.casefold()
    return "смит" in folded or "smith" in folded


def _replace_bit(old: str, new: str) -> str:
    if _is_smith(new) and (_norm(old) in _norm(new) or _norm(old).split(" ")[0] in _norm(new)):
        return f"{old} → в Смите"
    return f"{old} → {new}"


def _conflict_line(prev_actor: str, shared: list[str], version: int) -> str:
    items = ", ".join(shared[:4]) or "одно и то же"
    who = prev_actor or "прошлым сообщением"
    return (
        f"Конфликт с правкой {who}: оба меняли {items}. "
        f"Применил по порядку, сейчас версия {version}."
    )


def version_note(summary: str, version: int, conflict: str | None = None) -> str:
    lines: list[str] = []
    if summary:
        lines.append(f"изменения: {summary}")
    lines.append(f"сейчас версия {version}")
    if conflict:
        lines.append(conflict)
    return "\n".join(lines)


def render_posted_draft_html(
    draft: ProgramDraft,
    *,
    change: str | None = None,
    conflict: str | None = None,
) -> str:
    """Review card. Diff uses the same HTML path as a group vote blurb."""
    data = parse_draft(draft.draft_json)
    source = "Черновик от бота" if (draft.source or "") == "coach" else "Черновик"
    status = "К рассмотрению" if draft.status == OPEN_DRAFT else status_label(draft.status)
    version = int(draft.version or 1)
    lines = [
        f"{ui.b(source)} · {ui.b(status)} · версия {version}",
        ui.b(draft.name or "Вариант"),
        "",
    ]
    body = ""
    if draft.base_json:
        from app.services.program_diff_format import format_program_diff

        diff = compute_diff(parse_draft(draft.base_json), data)
        body = format_program_diff(diff, html=True)
    if not body:
        templates = data.get("templates") or []
        if not templates:
            body = "· пока пусто"
        else:
            chunks = []
            for index, tpl in enumerate(templates, 1):
                names = ", ".join(
                    ui.esc(ex.get("name") or "?") for ex in (tpl.get("exercises") or [])
                ) or "—"
                chunks.append(
                    f"{index}. {ui.b(tpl.get('name') or 'день')} — {names}"
                )
            body = "\n".join(chunks)
    lines.append(body)
    if change and change != "создан":
        lines.extend(["", f"{ui.b('изменения:')} {ui.esc(change)}"])
    if conflict:
        lines.append(ui.esc(conflict))
    lines.extend(
        [
            "",
            "<i>Живая программа не меняется, пока не нажмёте «Принять».</i>",
        ]
    )
    text = "\n".join(lines)
    return text if len(text) <= 4000 else text[:3999] + "…"


def approval_reply(draft_name: str, *, voted: bool) -> str:
    name = ui.esc(draft_name or "вариант")
    if voted:
        return f"Ок, остальное оставляем. Голос за «{name}» учтён."
    return (
        f"Ок, остальное оставляем. "
        f"Живая программа пока не менялась — на карточке черновика есть кнопка «Принять»."
    )


async def draft_lock(draft_id: int) -> asyncio.Lock:
    async with _locks_guard:
        lock = _locks.get(int(draft_id))
        if lock is None:
            lock = asyncio.Lock()
            _locks[int(draft_id)] = lock
        return lock


def _loads_ids(raw: str | None) -> list[int]:
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    out: list[int] = []
    for item in data:
        try:
            out.append(int(item))
        except (TypeError, ValueError):
            continue
    return out


def _dump_ids(ids: list[int]) -> str:
    seen: list[int] = []
    for item in ids:
        if item not in seen:
            seen.append(int(item))
    return json.dumps(seen)


async def _latest_revision(
    session: AsyncSession, draft_id: int
) -> ProgramDraftRevision | None:
    q = (
        select(ProgramDraftRevision)
        .where(ProgramDraftRevision.draft_id == int(draft_id))
        .order_by(ProgramDraftRevision.version.desc(), ProgramDraftRevision.id.desc())
        .limit(1)
    )
    return (await session.execute(q)).scalar_one_or_none()


async def latest_change(
    session: AsyncSession, draft_id: int
) -> tuple[str | None, str | None]:
    row = await _latest_revision(session, draft_id)
    if row is None:
        return None, None
    summary = (row.summary or "").strip() or None
    conflict = (row.conflict_note or "").strip() or None
    return summary, conflict


async def seed_initial_revision(
    session: AsyncSession, draft: ProgramDraft, *, actor_user_id: int | None
) -> None:
    existing = await _latest_revision(session, int(draft.id))
    if existing is not None:
        return
    draft.version = int(draft.version or 1)
    session.add(
        ProgramDraftRevision(
            draft_id=int(draft.id),
            version=int(draft.version),
            draft_json=draft.draft_json or "{}",
            actor_user_id=actor_user_id,
            summary="создан",
            touched_json="[]",
        )
    )
    await session.flush()


async def can_edit_named_draft(
    session: AsyncSession,
    draft: ProgramDraft,
    user: User,
    *,
    in_group: bool,
) -> bool:
    if draft.status != OPEN_DRAFT:
        return False
    if getattr(user, "is_admin", False):
        return True
    if draft.crew_id is None:
        return draft.author_user_id is not None and int(draft.author_user_id) == int(user.id)
    from app.services.crew import is_member

    if not await is_member(session, int(draft.crew_id), int(user.id)):
        return False
    if in_group:
        return True
    if draft.author_user_id is None:
        return True
    return int(draft.author_user_id) == int(user.id)


def _touch_set(raw: str | None) -> set[str]:
    try:
        data = json.loads(raw or "[]")
    except json.JSONDecodeError:
        return set()
    if not isinstance(data, list):
        return set()
    return {_norm(item) for item in data if _norm(item)}


async def _actor_name(session: AsyncSession, user_id: int | None) -> str:
    if not user_id:
        return ""
    user = await session.get(User, int(user_id))
    if user is None:
        return ""
    return user.display_name or user.short_code or ""


async def _write_revision(
    session: AsyncSession,
    draft: ProgramDraft,
    *,
    actor_user_id: int | None,
    summary: str,
    touched: list[str],
    body: str,
    conflict: str | None,
) -> int:
    prev = await _latest_revision(session, int(draft.id))
    if prev is None:
        # Keep the body from before this edit so undo can return to it.
        session.add(
            ProgramDraftRevision(
                draft_id=int(draft.id),
                version=int(draft.version or 1),
                draft_json=draft.draft_json or "{}",
                actor_user_id=draft.author_user_id,
                summary="создан",
                touched_json="[]",
            )
        )
        await session.flush()
        prev = await _latest_revision(session, int(draft.id))
    version = int(draft.version or 1) + 1
    if prev is not None:
        version = max(version, int(prev.version or 1) + 1)
    shared: list[str] = []
    if (
        prev is not None
        and actor_user_id is not None
        and prev.actor_user_id is not None
        and int(prev.actor_user_id) != int(actor_user_id)
    ):
        prev_touched = _touch_set(prev.touched_json)
        for item in touched:
            if _norm(item) in prev_touched and item not in shared:
                shared.append(item)
        if shared and not conflict:
            who = await _actor_name(session, prev.actor_user_id)
            conflict = _conflict_line(who, shared, version)
    draft.draft_json = body
    draft.version = version
    draft.updated_at = _now()
    session.add(
        ProgramDraftRevision(
            draft_id=int(draft.id),
            version=version,
            draft_json=body,
            actor_user_id=actor_user_id,
            summary=(summary or "")[:1000],
            touched_json=json.dumps(touched, ensure_ascii=False),
            conflict_note=conflict,
        )
    )
    await session.flush()
    return version


async def edit_named_draft(
    session: AsyncSession,
    ctx: Any,
    args: dict[str, Any],
) -> dict[str, Any]:
    """Apply ops or undo under the per-draft lock. Commits before releasing it."""
    raw_id = args.get("draft_id") if args.get("draft_id") is not None else getattr(ctx, "program_draft_id", None)
    try:
        draft_id = int(raw_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Не указан черновик. Ответь на карточку или нажми «Править»."}
    lock = await draft_lock(draft_id)
    async with lock:
        # Close the read snapshot so a queued edit sees the version just committed.
        await session.commit()
        draft = await session.get(ProgramDraft, draft_id)
        if draft is None:
            return {"ok": False, "error": "Черновик не найден."}
        await session.refresh(draft)
        in_group = getattr(ctx, "kind", "") == "chat_group"
        if not await can_edit_named_draft(session, draft, ctx.user, in_group=in_group):
            return {"ok": False, "error": "Этот черновик нельзя править отсюда."}
        if bool(args.get("undo")):
            result = await _undo_locked(session, draft, int(ctx.user.id))
        else:
            result = await _ops_locked(session, ctx, draft, args)
        if result.get("ok"):
            await session.commit()
            ctx.program_draft_id = int(draft.id)
            ctx.draft_edit_note = str(result.get("note") or "")
        return result


async def _ops_locked(
    session: AsyncSession,
    ctx: Any,
    draft: ProgramDraft,
    args: dict[str, Any],
) -> dict[str, Any]:
    ops = args.get("ops")
    if not isinstance(ops, list) or not ops:
        return {"ok": False, "error": "Нужен непустой ops — те же операции, что у edit_draft."}
    clean = [item for item in ops if isinstance(item, dict)]
    if not clean:
        return {"ok": False, "error": "ops должен быть списком объектов."}
    summary, touched = summarize_edit_ops(clean)
    prev_draft = ctx.draft
    scratch = SimpleNamespace(
        status="open",
        draft_json=draft.draft_json or "{}",
        crew_id=draft.crew_id,
        updated_at=None,
    )
    log_at = len(getattr(ctx, "actions_log", []) or [])
    try:
        ctx.draft = scratch
        from app.services.agent.p3_tools import edit_draft

        out = await edit_draft(ctx, {"ops": clean})
    finally:
        ctx.draft = prev_draft
        actions = getattr(ctx, "actions_log", None)
        if isinstance(actions, list):
            del actions[log_at:]
    if not out.get("ok"):
        return {"ok": False, "error": out.get("error") or "Не удалось применить правку."}
    results = list(out.get("results") or [])
    failed = next((item for item in results if not item.get("ok")), None)
    if failed is not None:
        return {
            "ok": False,
            "error": failed.get("error") or "Операция не применилась. Черновик не изменён.",
            "results": results,
        }
    body = scratch.draft_json or dump_draft(parse_draft(draft.draft_json))
    if body == (draft.draft_json or ""):
        return {"ok": False, "error": "Правка ничего не изменила."}
    version = await _write_revision(
        session,
        draft,
        actor_user_id=int(ctx.user.id),
        summary=summary,
        touched=touched,
        body=body,
        conflict=None,
    )
    rev = await _latest_revision(session, int(draft.id))
    conflict = (rev.conflict_note or "").strip() if rev is not None else ""
    note = version_note(summary, version, conflict or None)
    ctx.log(f"edit_program_draft#{draft.id} v{version}")
    return {
        "ok": True,
        "program_draft_id": int(draft.id),
        "version": version,
        "summary": summary,
        "conflict": conflict or None,
        "note": note,
        "actor_user_id": int(ctx.user.id),
    }


async def _undo_locked(
    session: AsyncSession,
    draft: ProgramDraft,
    actor_user_id: int,
) -> dict[str, Any]:
    rows = list(
        (
            await session.execute(
                select(ProgramDraftRevision)
                .where(ProgramDraftRevision.draft_id == int(draft.id))
                .order_by(ProgramDraftRevision.version.desc(), ProgramDraftRevision.id.desc())
            )
        )
        .scalars()
        .all()
    )
    if len(rows) < 2:
        return {"ok": False, "error": "Это первая версия — возвращать нечего."}
    current, previous = rows[0], rows[1]
    summary = f"возврат к версии {int(previous.version)}"
    version = await _write_revision(
        session,
        draft,
        actor_user_id=actor_user_id,
        summary=summary,
        touched=[],
        body=previous.draft_json or "{}",
        conflict=None,
    )
    note = f"Вернул содержимое версии {int(previous.version)}.\nсейчас версия {version}"
    return {
        "ok": True,
        "program_draft_id": int(draft.id),
        "version": version,
        "restored_version": int(previous.version),
        "summary": summary,
        "note": note,
        "undone_version": int(current.version),
    }


async def undo_named_draft(
    session: AsyncSession,
    draft: ProgramDraft,
    actor_user_id: int,
) -> dict[str, Any]:
    lock = await draft_lock(int(draft.id))
    async with lock:
        await session.commit()
        await session.refresh(draft)
        if draft.status != OPEN_DRAFT:
            return {"ok": False, "error": "Черновик уже закрыт."}
        result = await _undo_locked(session, draft, actor_user_id)
        if result.get("ok"):
            await session.commit()
        return result


async def record_draft_approval(
    session: AsyncSession,
    *,
    draft: ProgramDraft,
    user: User,
    bot: Any | None = None,
) -> dict[str, Any]:
    """Count a short «да» as a choice-vote ballot when that vote is open."""
    if draft.crew_id is None or draft.status != OPEN_DRAFT:
        return {"ok": True, "voted": False}
    vote = (
        await session.execute(
            select(ProgramChoiceVote)
            .where(
                ProgramChoiceVote.crew_id == int(draft.crew_id),
                ProgramChoiceVote.status == "open",
            )
            .order_by(ProgramChoiceVote.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if vote is None:
        return {"ok": True, "voted": False}
    key = next(
        (
            str(opt["key"])
            for opt in parse_options(vote.options_json)
            if opt.get("draft_id") is not None and int(opt["draft_id"]) == int(draft.id)
        ),
        None,
    )
    if key is None:
        return {"ok": True, "voted": False}
    cast = await cast_choice_ballot(session, int(vote.id), int(user.id), key)
    if not cast.get("ok"):
        return {"ok": True, "voted": False, "error": cast.get("error")}
    fin = await finalize_choice_vote(session, int(vote.id))
    if bot is not None and vote.group_chat_id and vote.group_message_id and fin.get("text"):
        try:
            from app.keyboards.drafts import choice_vote_kb

            kb = None
            if not fin.get("closed"):
                labels = [label for _, label in (fin.get("option_labels") or [])]
                kb = choice_vote_kb(int(vote.id), labels)
            await bot.edit_message_text(
                str(fin.get("text") or ""),
                chat_id=int(vote.group_chat_id),
                message_id=int(vote.group_message_id),
                reply_markup=kb,
                parse_mode="HTML",
            )
        except Exception:
            logger.debug("choice card refresh after approval failed", exc_info=True)
    return {
        "ok": True,
        "voted": True,
        "vote_id": int(vote.id),
        "closed": bool(fin.get("closed")),
    }


async def open_edit_session(
    session: AsyncSession,
    *,
    draft_id: int,
    chat_id: int,
    user_id: int | None,
    message_ids: list[int],
    awaiting: bool,
    root_message_id: int | None = None,
) -> ProgramDraftSession:
    now = _now()
    row = (
        await session.execute(
            select(ProgramDraftSession)
            .where(
                ProgramDraftSession.draft_id == int(draft_id),
                ProgramDraftSession.chat_id == int(chat_id),
                ProgramDraftSession.active.is_(True),
            )
            .order_by(ProgramDraftSession.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    ids = [int(x) for x in message_ids if x]
    if row is None:
        row = ProgramDraftSession(
            draft_id=int(draft_id),
            chat_id=int(chat_id),
            started_by_user_id=user_id,
            root_message_id=root_message_id,
            thread_ids_json=_dump_ids(ids),
            expires_at=now + EDIT_SESSION_TTL,
            awaiting=bool(awaiting),
            active=True,
            updated_at=now,
        )
        session.add(row)
    else:
        merged = _loads_ids(row.thread_ids_json) + ids
        if root_message_id and root_message_id not in merged:
            merged.append(int(root_message_id))
        row.thread_ids_json = _dump_ids(merged)
        row.expires_at = now + EDIT_SESSION_TTL
        row.awaiting = bool(awaiting)
        row.updated_at = now
        if root_message_id and row.root_message_id is None:
            row.root_message_id = int(root_message_id)
    await session.flush()
    return row


async def load_turn_context(
    session: AsyncSession, chat_id: int
) -> tuple[dict[int, int], int | None, list[SessionView]]:
    drafts = list(
        (
            await session.execute(
                select(ProgramDraft).where(
                    ProgramDraft.chat_id == int(chat_id),
                    ProgramDraft.status == OPEN_DRAFT,
                    ProgramDraft.message_id.is_not(None),
                )
            )
        )
        .scalars()
        .all()
    )
    by_message = {int(row.message_id): int(row.id) for row in drafts if row.message_id}
    latest = max((int(row.id) for row in drafts), default=None)
    sessions = list(
        (
            await session.execute(
                select(ProgramDraftSession).where(
                    ProgramDraftSession.chat_id == int(chat_id),
                    ProgramDraftSession.active.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    views = [
        SessionView(
            draft_id=int(row.draft_id),
            thread_ids=frozenset(_loads_ids(row.thread_ids_json)),
            expires_at=_aware(row.expires_at) or _now(),
            awaiting=bool(row.awaiting),
            active=bool(row.active),
        )
        for row in sessions
    ]
    return by_message, latest, views


async def resolve_draft_turn(
    session: AsyncSession,
    *,
    chat_id: int,
    text: str,
    reply_to_message_id: int | None,
    mentioned: bool,
    is_private: bool,
    now: datetime | None = None,
) -> DraftMatch | None:
    by_message, latest, views = await load_turn_context(session, chat_id)
    return match_draft_turn(
        text=text,
        reply_to_message_id=reply_to_message_id,
        mentioned=mentioned,
        draft_message_ids=by_message,
        latest_draft_id=latest,
        sessions=views,
        now=now or _now(),
        is_private=is_private,
    )


async def publish_draft_card(bot: Any, session: AsyncSession, draft_id: int, *, chat_id: int) -> int | None:
    """Edit the review card, or send it if this chat does not have one yet."""
    draft = await get_program_draft(session, int(draft_id))
    if draft is None or bot is None:
        return None
    change, conflict = await latest_change(session, int(draft.id))
    html = render_posted_draft_html(draft, change=change, conflict=conflict)
    from app.keyboards.drafts import posted_draft_kb

    markup = posted_draft_kb(int(draft.id), can_undo=int(draft.version or 1) > 1)
    target = int(draft.chat_id or chat_id)
    if draft.chat_id and draft.message_id:
        try:
            await bot.edit_message_text(
                html,
                chat_id=int(draft.chat_id),
                message_id=int(draft.message_id),
                reply_markup=markup,
                parse_mode="HTML",
            )
            return int(draft.message_id)
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return int(draft.message_id)
            logger.debug("draft card edit failed id=%s", draft.id, exc_info=True)
    try:
        sent = await bot.send_message(
            target,
            html,
            reply_markup=markup,
            parse_mode="HTML",
        )
    except Exception:
        logger.exception("draft card send failed id=%s", draft.id)
        return None
    draft.chat_id = int(target)
    draft.message_id = int(sent.message_id)
    draft.updated_at = _now()
    await session.flush()
    return int(sent.message_id)


async def augment_draft_reply(
    session: AsyncSession,
    *,
    raw: str,
    result: Any,
    question: str | None,
    user_id: int,
    bot: Any | None = None,
) -> str:
    """Append the version line and, if asked, count «остальное да» as a vote."""
    text = raw or ""
    draft_id = getattr(result, "program_draft_id", None)
    if not draft_id:
        return text
    note = str(getattr(result, "draft_edit_note", None) or "").strip()
    if note and note not in text:
        text = f"{text.rstrip()}\n\n{note}".strip() if text.strip() else note
    if question and has_approval_tail(question):
        draft = await session.get(ProgramDraft, int(draft_id))
        user = await session.get(User, int(user_id))
        voted = False
        if draft is not None and user is not None:
            recorded = await record_draft_approval(session, draft=draft, user=user, bot=bot)
            voted = bool(recorded.get("voted"))
            await session.commit()
        extra = approval_reply(draft.name if draft is not None else "", voted=voted)
        plain = re.sub(r"<[^>]+>", "", extra)
        if plain not in text and extra not in text:
            text = f"{text.rstrip()}\n\n{plain}".strip()
    return text


async def finish_draft_turn(
    bot: Any,
    *,
    result: Any,
    chat_id: int,
    user_id: int,
    bot_message_id: int | None,
    user_message_id: int | None,
    is_private: bool,
) -> None:
    draft_id = getattr(result, "program_draft_id", None)
    if not draft_id or bot is None:
        return
    from app.db.session import SessionLocal

    try:
        async with SessionLocal() as session:
            message_id = await publish_draft_card(
                bot, session, int(draft_id), chat_id=int(chat_id)
            )
            ids = [
                int(x)
                for x in (message_id, bot_message_id, user_message_id)
                if x
            ]
            draft = await session.get(ProgramDraft, int(draft_id))
            root = int(draft.message_id) if draft is not None and draft.message_id else None
            await open_edit_session(
                session,
                draft_id=int(draft_id),
                chat_id=int(chat_id),
                user_id=int(user_id),
                message_ids=ids,
                awaiting=bool(is_private),
                root_message_id=root,
            )
            await session.commit()
    except Exception:
        logger.exception("finish draft turn failed draft=%s", draft_id)


def named_draft_edit_block(draft_id: int, name: str, version: int) -> str:
    """System prompt for a turn that is bound to one named draft."""
    title = name or "вариант"
    return (
        "## Сессия правки именованного черновика\n"
        f"Сейчас открыт черновик program_draft_id={int(draft_id)} "
        f"«{title}», версия {int(version)}, статус «к рассмотрению».\n"
        "Это НЕ живая программа и НЕ scratch open_draft.\n"
        "- Изменить ЭТОТ черновик: только edit_program_draft(ops=[...]) "
        "(или undo=true, чтобы вернуть прошлую версию).\n"
        "- ops — те же операции, что у edit_draft: add_day, rename_day, delete_day, "
        "add_exercise, update_exercise, remove_exercise, replace_exercise, "
        "move_exercise (day_key переносит в другой день), set_superset, clear_superset, "
        "set_schedule, set_schedule_mode, reorder_days.\n"
        "- Тренажёр («в Смите», не свободный гриф): update_exercise(machine=...) "
        "или replace_exercise с новым названием.\n"
        "- save_program_draft создаёт НОВЫЙ вариант. Не вызывай его, чтобы поправить текущий.\n"
        "- open_draft, edit_draft, add_exercise и submit_draft правят живую программу "
        "(или её scratch). В этой сессии их нет.\n"
        "- list_program_drafts и get_program — только посмотреть.\n"
        "- ask_user и send_update работают как обычно.\n"
        "- После правки одна-две фразы: что изменилось и какая версия сейчас. "
        "Если tool вернул conflict — процитируй эту строку.\n"
        "- «остальное да» значит «кроме названной правки всё оставить». Не переписывай остальное."
    )
