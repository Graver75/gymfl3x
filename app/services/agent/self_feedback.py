"""Coach self-feedback, same trick as Songularity (midi-orchestra).

The model may attach hidden fields to any tool call, or call the optional
``report_friction`` tool once after real work. Those fields are stripped
before the real handler runs, so they never change the tool and never ride
along into the user-visible reply. Nothing here is a second model call
unless ``AGENT_FEEDBACK_REFLECT`` is turned on.

Songularity writes JSONL (``server/agent_loop.py``, ``server/agent_debug.py``)
and mines it offline (``scripts/mine_agent_logs.py``). Gymflex stores the
same categories on ``agent_runs`` because the owner reads them in «Админка».
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("gymflex.agent.feedback")

REPORT_FRICTION = "report_friction"

# Hidden args. Popped off every tool before the handler sees them.
SIDECAR_KEYS: tuple[str, ...] = (
    "debug_note",
    "would_improve",
    "would_automate",
    "propose_new_tool",
    "propose_tool_change",
    "confusing",
    "missing_data",
)

KINDS: frozenset[str] = frozenset(
    {
        "bug",
        "tool_failure",
        "missing_tool",
        "missing_data",
        "confusing",
        "improve",
        "friction",
        "note",
    }
)
SEVERITIES: frozenset[str] = frozenset({"info", "low", "medium", "high"})

KIND_CODES: dict[str, str | None] = {
    "all": None,
    "bug": "bug",
    "fail": "tool_failure",
    "tool": "missing_tool",
    "data": "missing_data",
    "conf": "confusing",
    "idea": "improve",
    "fric": "friction",
    "note": "note",
}
SEV_CODES: dict[str, str | None] = {
    "all": None,
    "low": "low",
    "med": "medium",
    "high": "high",
}
KIND_LABELS: dict[str, str] = {
    "bug": "баг",
    "tool_failure": "сбой tool",
    "missing_tool": "нет tool",
    "missing_data": "нет данных",
    "confusing": "инструкция",
    "improve": "идея",
    "friction": "трение",
    "note": "заметка",
}
KIND_EMOJI: dict[str, str] = {
    "bug": "🐞",
    "tool_failure": "🛠",
    "improve": "💡",
    "missing_data": "❓",
    "friction": "⚠️",
    "missing_tool": "🧩",
    "confusing": "😕",
    "note": "📝",
}
SEV_EMOJI: dict[str, str] = {
    "high": "🔴",
    "medium": "🟠",
    "low": "🟢",
    "info": "⚪",
}
_COUNT_ORDER: tuple[str, ...] = (
    "bug",
    "tool_failure",
    "missing_data",
    "friction",
    "improve",
    "missing_tool",
    "confusing",
    "note",
)
_MSK = ZoneInfo("Europe/Moscow")
_TG_LIMIT = 4000
_BODY_CHUNK = 900

_LEAK_RE = re.compile(
    r"report_friction|debug_note|would_improve|would_automate|"
    r"propose_new_tool|propose_tool_change|\bbug_report\b",
    re.I,
)
_EXC_RE = re.compile(r"^[A-Za-z_]*(?:Error|Exception)\b")
_NUM_RE = re.compile(r"\b\d+(?:[.,]\d+)?\b")

FEEDBACK_BRIEF = (
    "Заметки разработчику — только логи, юзер их не видит и в ответ их не пересказывай. "
    "На любой tool можно дописать необязательные поля: debug_note, would_improve, "
    "would_automate, propose_new_tool, propose_tool_change, confusing, missing_data. "
    "Их снимут до выполнения. "
    "report_friction НЕОБЯЗАТЕЛЕН: один раз, после настоящей работы, до финального ответа, "
    "и только если было реальное трение, баг, не хватило tool/данных или есть идея. "
    "Не первым и не единственным действием, не на «привет». Работу не делает и ход не кончает. "
    "Если результат tool противоречит тому, что ты сделал — bug_report "
    "(title, what_i_did, expected, actual, region, severity=low|medium|high). "
    "Сам исправился в этом же ходе — severity=low, не medium/high."
)

_DEBUG_NOTE_PROP = {
    "type": "string",
    "description": "Лог разработчика, юзер не видит: что ожидал / что проверяешь.",
}
_SIDECAR_PROPS: dict[str, str] = {
    "would_improve": "Необязательно: что улучшить в tools.",
    "would_automate": "Необязательно: что автоматизировать.",
    "propose_new_tool": "Необязательно: какого tool не хватает (имя, зачем, аргументы).",
    "propose_tool_change": "Необязательно: что поменять в существующем tool.",
    "confusing": "Необязательно: какая инструкция сбила с толку.",
    "missing_data": "Необязательно: каких данных не хватило.",
}

REPORT_FRICTION_DEF: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": REPORT_FRICTION,
        "description": (
            "Необязательная заметка разработчику (только лог, не для юзера). "
            "После работы, до финального ответа, если было трение или идея. "
            "Не первым действием и не вместо запроса. Ход не заканчивает."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "expected": {"type": "string"},
                "actual": {"type": "string"},
                "would_improve": {"type": "string"},
                "would_automate": {"type": "string"},
                "propose_new_tool": {"type": "string"},
                "propose_tool_change": {"type": "string"},
                "confusing": {"type": "string"},
                "missing_data": {"type": "string"},
                "bug_report": {
                    "type": "object",
                    "description": "Только сам баг. Идеи — в полях выше.",
                    "properties": {
                        "title": {"type": "string"},
                        "what_i_did": {"type": "string"},
                        "expected": {"type": "string"},
                        "actual": {"type": "string"},
                        "region": {"type": "string"},
                        "severity": {
                            "type": "string",
                            "description": "low | medium | high",
                        },
                    },
                },
            },
        },
    },
}

_REFLECT_SYSTEM = (
    "Служебный JSON для разработчиков Gymflex. Юзер это не увидит. "
    "Только JSON без markdown. Нет замечаний: {\"items\":[]}. "
    "Иначе {\"items\":[{\"kind\":\"bug|tool_failure|missing_tool|missing_data|"
    "confusing|improve\",\"severity\":\"low|medium|high\",\"tool\":\"\","
    "\"title\":\"\",\"text\":\"\"}]}. Максимум 3 пункта, text до 240 символов. "
    "Не выдумывай баги."
)

_MAX_ITEMS = 24
_AGG_SCAN = 400


def feedback_enabled() -> bool:
    try:
        from app.config import get_settings

        return bool(get_settings().agent_feedback)
    except Exception:
        return True


def reflect_mode() -> str:
    try:
        from app.config import get_settings

        mode = str(get_settings().agent_feedback_reflect or "off")
    except Exception:
        return "off"
    if mode in {"always", "fail"}:
        return mode
    return "off"


def notify_enabled() -> bool:
    try:
        from app.config import get_settings

        return bool(get_settings().agent_feedback_notify)
    except Exception:
        return False


def feedback_system_suffix() -> str:
    if not feedback_enabled():
        return ""
    return FEEDBACK_BRIEF


def parameters_with_feedback(params: dict[str, Any] | None) -> dict[str, Any]:
    """Copy of a tool schema plus hidden feedback fields. Does not mutate the original."""
    src = params if isinstance(params, dict) else {}
    if not feedback_enabled():
        return src
    out = dict(src)
    props = dict(out.get("properties") or {})
    if "debug_note" not in props:
        props["debug_note"] = dict(_DEBUG_NOTE_PROP)
        for key, desc in _SIDECAR_PROPS.items():
            props.setdefault(key, {"type": "string", "description": desc})
    out["properties"] = props
    return out


def report_friction_schema() -> dict[str, Any] | None:
    if not feedback_enabled():
        return None
    return REPORT_FRICTION_DEF


def catalog_line() -> str:
    if not feedback_enabled():
        return ""
    return (
        "- report_friction({expected, actual, bug_report, would_improve, …}) — "
        "необязательная заметка разработчику после работы; юзер её не видит. "
        "Те же поля можно дописать в args любого другого вызова."
    )


def _clip(value: Any, limit: int) -> str:
    text = " ".join(str(value or "").split()).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _severity(raw: Any, default: str = "low") -> str:
    text = str(raw or "").strip().lower()
    if text in {"med", "mid"}:
        return "medium"
    if text in SEVERITIES:
        return text
    return default


def dedupe_key(*parts: Any) -> str:
    bits = []
    for part in parts:
        text = _NUM_RE.sub("N", str(part or "").lower())
        text = re.sub(r"\s+", " ", text).strip()
        if text:
            bits.append(text[:240])
    raw = "|".join(bits)[:400]
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def make_item(
    *,
    kind: str,
    severity: str,
    title: str,
    body: str = "",
    tool_name: str | None = None,
    source: str,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    kind_n = kind if kind in KINDS else "note"
    sev = severity if severity in SEVERITIES else "low"
    title_c = _clip(title, 200)
    body_c = _clip(body, 2000)
    if not title_c and not body_c:
        return None
    if not title_c:
        title_c = _clip(body_c, 200)
    tool = _clip(tool_name, 64) or None
    cleaned_detail = None
    if detail:
        cleaned_detail = {
            k: _clip(v, 800)
            for k, v in detail.items()
            if v and k in {"what_i_did", "expected", "actual", "region"}
        } or None
    return {
        "kind": kind_n,
        "severity": sev,
        "tool_name": tool,
        "title": title_c,
        "body": body_c or title_c,
        "detail": cleaned_detail,
        "source": _clip(source, 24) or "friction",
        "dedupe_key": dedupe_key(kind_n, tool or "", title_c, body_c),
    }


def _text_item(
    kind: str,
    severity: str,
    text: Any,
    *,
    tool_name: str | None,
    source: str,
    title_prefix: str = "",
) -> dict[str, Any] | None:
    body = _clip(text, 2000)
    if not body:
        return None
    title = _clip(f"{title_prefix}{body}" if title_prefix else body, 200)
    return make_item(
        kind=kind,
        severity=severity,
        title=title,
        body=body,
        tool_name=tool_name,
        source=source,
    )


def items_from_sidecar(tool_name: str, sidecar: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    note = _text_item(
        "note", "info", sidecar.get("debug_note"), tool_name=tool_name, source="sidecar"
    )
    if note:
        out.append(note)
    mapping = (
        ("would_improve", "improve", "low", ""),
        ("would_automate", "improve", "low", "авто: "),
        ("propose_new_tool", "missing_tool", "low", ""),
        ("propose_tool_change", "improve", "low", "tool: "),
        ("confusing", "confusing", "low", ""),
        ("missing_data", "missing_data", "low", ""),
    )
    for key, kind, sev, prefix in mapping:
        item = _text_item(
            kind,
            sev,
            sidecar.get(key),
            tool_name=tool_name,
            source="sidecar",
            title_prefix=prefix,
        )
        if item:
            out.append(item)
    return out


def items_from_friction(args: dict[str, Any], *, tool_name: str | None = None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    bug = args.get("bug_report")
    if isinstance(bug, dict) and bug:
        title = _clip(bug.get("title") or bug.get("actual") or bug.get("what_i_did"), 200)
        body = _clip(bug.get("actual") or bug.get("what_i_did") or title, 2000)
        item = make_item(
            kind="bug",
            severity=_severity(bug.get("severity"), "medium"),
            title=title or "баг",
            body=body or title or "баг",
            tool_name=tool_name,
            source="friction",
            detail={
                "what_i_did": bug.get("what_i_did"),
                "expected": bug.get("expected"),
                "actual": bug.get("actual"),
                "region": bug.get("region"),
            },
        )
        if item:
            out.append(item)
    expected = _clip(args.get("expected"), 800)
    actual = _clip(args.get("actual"), 800)
    if expected or actual:
        item = make_item(
            kind="friction",
            severity="low",
            title=_clip(actual or expected, 200),
            body=_clip(
                " · ".join(
                    bit
                    for bit in (
                        f"ожидал: {expected}" if expected else "",
                        f"факт: {actual}" if actual else "",
                    )
                    if bit
                ),
                2000,
            ),
            tool_name=tool_name,
            source="friction",
            detail={"expected": expected, "actual": actual},
        )
        if item:
            out.append(item)
    out.extend(
        items_from_sidecar(
            tool_name or REPORT_FRICTION,
            {k: args.get(k) for k in SIDECAR_KEYS},
        )
    )
    # Sidecar marks source=sidecar; friction tool is one call, keep source honest.
    for item in out:
        if item.get("source") == "sidecar":
            item["source"] = "friction"
    return out


def split_feedback_args(
    name: str, args: dict[str, Any] | None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return (handler args, feedback items). Handler args never contain sidecar keys."""
    raw = dict(args) if isinstance(args, dict) else {}
    if name == REPORT_FRICTION:
        return {}, items_from_friction(raw, tool_name=REPORT_FRICTION)
    sidecar = {key: raw.pop(key, None) for key in SIDECAR_KEYS}
    raw.pop("bug_report", None)
    return raw, items_from_sidecar(name, sidecar)


def absorb_feedback(ctx: Any, items: list[dict[str, Any]]) -> None:
    bucket: list[dict[str, Any]] = getattr(ctx, "feedback_items", None)
    if bucket is None:
        bucket = []
        ctx.feedback_items = bucket
    seen = {str(item.get("dedupe_key") or "") for item in bucket}
    for item in items:
        if not item:
            continue
        key = str(item.get("dedupe_key") or "")
        if not key or key in seen:
            continue
        if len(bucket) >= _MAX_ITEMS:
            break
        seen.add(key)
        bucket.append(item)


def friction_should_bounce(ctx: Any) -> bool:
    """First report_friction before any real tool is a soft skip, not a failure.

    A later call is kept (Songularity ``friction_bounce_result``).
    """
    if getattr(ctx, "feedback_bounced", False):
        return False
    for step in getattr(ctx, "tool_trace", None) or []:
        if not isinstance(step, dict):
            continue
        name = str(step.get("name") or "")
        if name and name != REPORT_FRICTION:
            return False
    return True


def scrub_user_reply(text: str | None) -> str | None:
    """Drop lines that would leak developer-feedback fields into the chat reply."""
    if text is None:
        return None
    kept: list[str] = []
    for line in str(text).splitlines():
        if _LEAK_RE.search(line):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def _exceptionish(error: str) -> bool:
    return bool(_EXC_RE.search(error.strip()))


def collect_run_feedback(ctx: Any, extra: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Model notes plus automatic tool failures. Empty when the feature is off."""
    if not feedback_enabled():
        return []
    items: list[dict[str, Any]] = [
        dict(item) for item in (getattr(ctx, "feedback_items", None) or []) if item
    ]
    seen = {str(item.get("dedupe_key") or "") for item in items}
    for step in getattr(ctx, "tool_trace", None) or []:
        if not isinstance(step, dict) or step.get("ok") is not False:
            continue
        name = str(step.get("name") or "")
        if not name or name == REPORT_FRICTION:
            continue
        err = _clip(step.get("error") or "tool failed", 800)
        item = make_item(
            kind="tool_failure",
            severity="high" if _exceptionish(err) else "medium",
            title=f"{name}: {err[:80]}",
            body=err,
            tool_name=name,
            source="trace",
        )
        if item is None:
            continue
        key = item["dedupe_key"]
        if key in seen or len(items) >= _MAX_ITEMS:
            continue
        seen.add(key)
        items.append(item)
    for item in extra or []:
        key = str(item.get("dedupe_key") or "")
        if not key or key in seen or len(items) >= _MAX_ITEMS:
            continue
        seen.add(key)
        items.append(item)
    return items


def parse_reflect_payload(text: str | None) -> list[dict[str, Any]]:
    raw = (text or "").strip()
    if not raw:
        return []
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I).strip()
    start_obj = raw.find("{")
    start_arr = raw.find("[")
    starts = [i for i in (start_obj, start_arr) if i >= 0]
    if not starts:
        return []
    raw = raw[min(starts) :]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        end = max(raw.rfind("}"), raw.rfind("]"))
        if end < 0:
            return []
        try:
            data = json.loads(raw[: end + 1])
        except json.JSONDecodeError:
            return []
    rows: list[Any]
    if isinstance(data, dict):
        inner = data.get("items")
        rows = inner if isinstance(inner, list) else [data]
    elif isinstance(data, list):
        rows = data
    else:
        return []
    out: list[dict[str, Any]] = []
    for row in rows[:3]:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("kind") or "improve").strip().lower()
        if kind not in KINDS or kind == "note":
            kind = "improve"
        item = make_item(
            kind=kind,
            severity=_severity(row.get("severity"), "low"),
            title=str(row.get("title") or row.get("text") or ""),
            body=str(row.get("text") or row.get("body") or row.get("title") or ""),
            tool_name=str(row.get("tool") or row.get("tool_name") or "") or None,
            source="reflect",
        )
        if item:
            out.append(item)
    return out


def _reflect_user_text(
    *,
    question: str | None,
    tool_trace: list[dict[str, Any]],
    finish_reason: str | None,
) -> str:
    lines = [f"Вопрос: {_clip(question, 300) or '—'}"]
    if finish_reason:
        lines.append(f"finish_reason: {_clip(finish_reason, 32)}")
    lines.append("tools:")
    shown = 0
    for step in tool_trace:
        if not isinstance(step, dict):
            continue
        name = str(step.get("name") or "")
        if not name or name == REPORT_FRICTION:
            continue
        if shown >= 6:
            break
        shown += 1
        if step.get("ok") is False:
            lines.append(f"- {name} FAIL: {_clip(step.get('error'), 160)}")
        else:
            lines.append(f"- {name} ok")
    if shown == 0:
        lines.append("- нет")
    lines.append("Заметки модели уже есть: нет. Верни JSON.")
    return "\n".join(lines)


async def maybe_reflect(ctx: Any, *, provider_id: str) -> list[dict[str, Any]]:
    """Optional compact second call. Default off. Never raises. Not billed to the user."""
    mode = reflect_mode()
    if mode == "off" or not feedback_enabled():
        return []
    existing = list(getattr(ctx, "feedback_items", None) or [])
    has_model = any(item.get("source") in {"friction", "sidecar"} for item in existing)
    trace = list(getattr(ctx, "tool_trace", None) or [])
    has_fail = any(
        isinstance(step, dict)
        and step.get("ok") is False
        and str(step.get("name") or "") != REPORT_FRICTION
        for step in trace
    )
    if mode == "fail" and (not has_fail or has_model):
        return []
    if mode == "always" and has_model:
        return []
    try:
        from app.services.llm_providers import generate_with_provider

        _pid, result = await generate_with_provider(
            provider_id=provider_id,
            system=_REFLECT_SYSTEM,
            user_text=_reflect_user_text(
                question=getattr(ctx, "question", None),
                tool_trace=trace,
                finish_reason=getattr(ctx, "finish_reason", None),
            ),
            history=[],
            max_tokens=220,
        )
    except Exception:
        logger.debug("agent feedback reflect failed", exc_info=True)
        return []
    if getattr(result, "status", None) != "ok":
        return []
    try:
        ctx.prompt_tokens = int(getattr(ctx, "prompt_tokens", 0) or 0) + int(
            getattr(result, "prompt_tokens", 0) or 0
        )
        ctx.output_tokens = int(getattr(ctx, "output_tokens", 0) or 0) + int(
            getattr(result, "output_tokens", 0) or 0
        )
        fr = getattr(result, "finish_reason", None)
        if fr and not getattr(ctx, "finish_reason", None):
            ctx.finish_reason = str(fr)[:32]
    except Exception:
        pass
    return parse_reflect_payload(getattr(result, "text", None))


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


async def _high_seen_recently(
    session: AsyncSession, dedupe: str, run_id: int
) -> bool:
    from app.db.models import AgentRunFeedback

    rows = (
        (
            await session.execute(
                select(AgentRunFeedback.created_at)
                .where(
                    AgentRunFeedback.dedupe_key == dedupe,
                    AgentRunFeedback.severity == "high",
                    AgentRunFeedback.agent_run_id != run_id,
                )
                .order_by(AgentRunFeedback.id.desc())
                .limit(5)
            )
        )
        .scalars()
        .all()
    )
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    for created in rows:
        stamp = _as_utc(created)
        if stamp is not None and stamp >= cutoff:
            return True
    return False


async def notify_high_feedback(bot: Any, session: AsyncSession, run: Any, items: list[dict[str, Any]]) -> None:
    """One admin ping for fresh high-severity bugs. Never raises. Not shown to athletes."""
    if bot is None or not notify_enabled():
        return
    highs = [
        item
        for item in items
        if item.get("severity") == "high" and item.get("kind") in {"bug", "tool_failure"}
    ]
    if not highs:
        return
    fresh: list[dict[str, Any]] = []
    for item in highs:
        key = str(item.get("dedupe_key") or "")
        if not key:
            continue
        try:
            if await _high_seen_recently(session, key, int(run.id)):
                continue
        except Exception:
            logger.debug("feedback dedupe lookup failed", exc_info=True)
        fresh.append(item)
    if not fresh:
        return
    try:
        from app import ui_copy as ui
        from app.config import get_settings

        ids = list(get_settings().admin_telegram_ids or [])
        if not ids:
            return
        lines = [
            f"⚠️ <b>Агент · high</b> · ход #{int(run.id)}",
            ui.esc(getattr(run, "user_label", None) or "—"),
        ]
        for item in fresh[:3]:
            kind = KIND_LABELS.get(str(item.get("kind")), str(item.get("kind")))
            lines.append(f"· {ui.esc(kind)}: {ui.esc(_clip(item.get('title'), 140))}")
        lines.append("Админка → Заметки агента")
        text = "\n".join(lines)
        for tid in ids:
            try:
                await bot.send_message(int(tid), text)
            except Exception:
                logger.debug("feedback ping failed tg=%s", tid, exc_info=True)
    except Exception:
        logger.debug("feedback ping setup failed", exc_info=True)


async def feedback_for_run(session: AsyncSession, run_id: int) -> list[Any]:
    from app.db.models import AgentRunFeedback

    rows = (
        (
            await session.execute(
                select(AgentRunFeedback)
                .where(AgentRunFeedback.agent_run_id == run_id)
                .order_by(AgentRunFeedback.id.asc())
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def feedback_for_runs(
    session: AsyncSession, run_ids: list[int]
) -> dict[int, list[Any]]:
    from app.db.models import AgentRunFeedback

    out: dict[int, list[Any]] = {int(rid): [] for rid in run_ids}
    if not run_ids:
        return out
    rows = (
        (
            await session.execute(
                select(AgentRunFeedback)
                .where(AgentRunFeedback.agent_run_id.in_(run_ids))
                .order_by(AgentRunFeedback.id.asc())
            )
        )
        .scalars()
        .all()
    )
    for row in rows:
        out.setdefault(int(row.agent_run_id), []).append(row)
    return out


def _filtered_ids_stmt(kind: str | None, severity: str | None):
    from app.db.models import AgentRun, AgentRunFeedback

    stmt = select(AgentRun.id)
    if kind or severity:
        stmt = stmt.join(
            AgentRunFeedback, AgentRunFeedback.agent_run_id == AgentRun.id
        )
        if kind:
            stmt = stmt.where(AgentRunFeedback.kind == kind)
        if severity:
            stmt = stmt.where(AgentRunFeedback.severity == severity)
        stmt = stmt.distinct()
    return stmt.order_by(AgentRun.id.desc())


async def list_feedback_runs(
    session: AsyncSession,
    *,
    kind: str | None = None,
    severity: str | None = None,
    offset: int = 0,
    limit: int = 8,
) -> tuple[list[Any], int]:
    from app.db.models import AgentRun

    id_stmt = _filtered_ids_stmt(kind, severity)
    total = int(
        (
            await session.execute(
                select(func.count()).select_from(id_stmt.subquery())
            )
        ).scalar_one()
        or 0
    )
    ids = list(
        (
            await session.execute(
                id_stmt.offset(max(0, offset)).limit(max(1, min(limit, 20)))
            )
        )
        .scalars()
        .all()
    )
    if not ids:
        return [], total
    rows = list(
        (
            await session.execute(
                select(AgentRun)
                .where(AgentRun.id.in_(ids))
                .order_by(AgentRun.id.desc())
            )
        )
        .scalars()
        .all()
    )
    return rows, total


async def aggregate_feedback(
    session: AsyncSession, *, kind: str | None = None, scan: int = _AGG_SCAN, top: int = 12
) -> tuple[list[dict[str, Any]], int]:
    """Group recent items by normalized text. Recurring = count ≥ 2."""
    from app.db.models import AgentRunFeedback

    stmt = select(AgentRunFeedback).order_by(AgentRunFeedback.id.desc()).limit(max(1, scan))
    if kind:
        stmt = stmt.where(AgentRunFeedback.kind == kind)
    rows = list((await session.execute(stmt)).scalars().all())
    groups: dict[str, dict[str, Any]] = {}
    rank = {"info": 0, "low": 1, "medium": 2, "high": 3}
    for row in rows:
        key = row.dedupe_key or str(row.id)
        group = groups.get(key)
        if group is None:
            group = {
                "key": key,
                "n": 0,
                "kind": row.kind,
                "severity": row.severity or "low",
                "title": row.title or "",
                "body": row.body or "",
                "tool": row.tool_name,
                "latest_at": row.created_at,
                "run_ids": [],
            }
            groups[key] = group
        group["n"] += 1
        if rank.get(row.severity or "", 0) > rank.get(group["severity"], 0):
            group["severity"] = row.severity
        if row.agent_run_id not in group["run_ids"] and len(group["run_ids"]) < 6:
            group["run_ids"].append(int(row.agent_run_id))
    ranked = sorted(groups.values(), key=lambda g: (-int(g["n"]), str(g["title"])))
    return ranked[:top], len(rows)


def _item_fields(item: Any) -> dict[str, Any]:
    if isinstance(item, dict):
        return {
            "kind": str(item.get("kind") or ""),
            "severity": str(item.get("severity") or ""),
            "title": str(item.get("title") or ""),
            "body": str(item.get("body") or ""),
            "tool": item.get("tool_name") or item.get("tool"),
            "when": item.get("latest_at") or item.get("created_at"),
        }
    return {
        "kind": str(getattr(item, "kind", "") or ""),
        "severity": str(getattr(item, "severity", "") or ""),
        "title": str(getattr(item, "title", "") or ""),
        "body": str(getattr(item, "body", "") or ""),
        "tool": getattr(item, "tool_name", None),
        "when": getattr(item, "created_at", None),
    }


def format_msk(when: datetime | None) -> str:
    """Clock time in Europe/Moscow, ``dd.mm HH:MM``."""
    stamp = _as_utc(when)
    if stamp is None:
        return "—"
    return stamp.astimezone(_MSK).strftime("%d.%m %H:%M")


def _kind_emoji(kind: str) -> str:
    return KIND_EMOJI.get(kind, "📝")


def _sev_emoji(severity: str) -> str:
    return SEV_EMOJI.get(severity, "⚪")


def _quote(text: str, *, expandable: bool) -> str:
    from app import ui_copy as ui

    tag = "blockquote expandable" if expandable else "blockquote"
    return f"<{tag}>{ui.esc(text)}</blockquote>"


def _body_quotes(body: str) -> list[str]:
    from app import ui_copy as ui

    text = str(body or "").strip()
    if not text:
        return []
    expandable = len(text) > 160 or "\n" in text
    pieces: list[str] = []
    buf = ""
    for char in text:
        trial = buf + char
        if buf and len(ui.esc(trial)) > _BODY_CHUNK:
            pieces.append(buf)
            buf = char
        else:
            buf = trial
    if buf:
        pieces.append(buf)
    return [_quote(part, expandable=expandable) for part in pieces]


def format_note_blocks(item: Any, *, when: datetime | None = None) -> list[str]:
    """One or more HTML blocks: emoji, bold title, tool, Moscow time, body."""
    from app import ui_copy as ui

    fields = _item_fields(item)
    title = _clip(fields["title"].strip() or "без заголовка", 180)
    kind = fields["kind"]
    sev = fields["severity"]
    head = f"{_kind_emoji(kind)} {_sev_emoji(sev)} <b>{ui.esc(title)}</b>"
    meta: list[str] = []
    tool = str(fields["tool"] or "").strip()
    if tool:
        meta.append(f"<code>{ui.esc(tool)}</code>")
    stamp = when if when is not None else fields["when"]
    if stamp is not None:
        meta.append(ui.esc(format_msk(stamp)))
    lines = [head]
    if meta:
        lines.append(" · ".join(meta))
    quotes = _body_quotes(fields["body"] if fields["body"].strip() != title else "")
    if not quotes:
        return ["\n".join(lines)]
    first = "\n".join(lines + [quotes[0]])
    return [first, *quotes[1:]]


def format_feedback_item_line(item: Any) -> str:
    """Single escaped line for the older agent-run card."""
    from app import ui_copy as ui

    fields = _item_fields(item)
    title = _clip(fields["title"] or fields["body"], 80)
    tool = str(fields["tool"] or "").strip()
    tool_bit = f" · {ui.esc(tool)}" if tool else ""
    return (
        f"{_kind_emoji(fields['kind'])} {_sev_emoji(fields['severity'])} "
        f"{ui.esc(title)}{tool_bit}"
    )


def _tags_balanced(text: str) -> bool:
    opens = len(re.findall(r"<blockquote(?: expandable)?>", text))
    if opens != text.count("</blockquote>"):
        return False
    if text.count("<b>") != text.count("</b>"):
        return False
    if text.count("<code>") != text.count("</code>"):
        return False
    if text.count("<i>") != text.count("</i>"):
        return False
    return True


def split_feedback_messages(text: str, limit: int = _TG_LIMIT) -> list[str]:
    """Split HTML on blank lines so every message stays under the Telegram cap."""
    raw = (text or "").strip()
    if not raw:
        return []
    if len(raw) <= limit and _tags_balanced(raw):
        return [raw]
    blocks = [part.strip() for part in re.split(r"\n\s*\n", raw) if part.strip()]
    chunks: list[str] = []
    buf = ""
    for block in blocks:
        if len(block) > limit:
            if buf:
                chunks.append(buf)
                buf = ""
            # A single oversized block is already tag-balanced; hard-split by lines
            # only if it still exceeds the cap (should be rare after body chunking).
            if len(block) <= 4096:
                chunks.append(block)
            else:
                for i in range(0, len(block), limit):
                    chunks.append(block[i : i + limit])
            continue
        candidate = f"{buf}\n\n{block}" if buf else block
        if buf and len(candidate) > limit:
            chunks.append(buf)
            buf = block
        else:
            buf = candidate
    if buf:
        chunks.append(buf)
    return [part for part in chunks if part]


def _type_counts(items: list[Any]) -> str:
    counts: dict[str, int] = {}
    for item in items:
        kind = _item_fields(item)["kind"] or "note"
        counts[kind] = counts.get(kind, 0) + 1
    bits = [
        f"{_kind_emoji(kind)}{counts[kind]}"
        for kind in _COUNT_ORDER
        if counts.get(kind)
    ]
    return " ".join(bits)


def format_run_line(run: Any, items: list[Any], *, index: int | None = None) -> str:
    """One compact list row: time, user, question, notes by type, tokens."""
    from app import ui_copy as ui

    when = format_msk(getattr(run, "created_at", None))
    who = ui.esc(getattr(run, "user_label", None) or "?")
    question = _clip(getattr(run, "question", None) or "—", 32)
    notes = _type_counts(items) or "—"
    pin = int(getattr(run, "prompt_tokens", 0) or 0)
    pout = int(getattr(run, "output_tokens", 0) or 0)
    prefix = f"{index}. " if index else ""
    return (
        f"{prefix}<b>{ui.esc(when)}</b> {who} · «{ui.esc(question)}» "
        f"· {notes} · {pin}+{pout}"
    )


def resolve_filter(kind_code: str | None, sev_code: str | None) -> tuple[str, str, str | None, str | None]:
    kind_c = kind_code if kind_code in KIND_CODES else "all"
    sev_c = sev_code if sev_code in SEV_CODES else "all"
    return kind_c, sev_c, KIND_CODES[kind_c], SEV_CODES[sev_c]


def _worst(items: list[Any]) -> str:
    rank = {"info": 0, "low": 1, "medium": 2, "high": 3}
    best = ""
    score = -1
    for item in items:
        sev = str(getattr(item, "severity", "") or "")
        if rank.get(sev, 0) > score:
            score = rank.get(sev, 0)
            best = sev
    return best


def feedback_counts(
    grouped: dict[int, list[Any]],
    *,
    kind: str | None = None,
    severity: str | None = None,
) -> dict[int, tuple[int, str]]:
    out: dict[int, tuple[int, str]] = {}
    for rid, items in grouped.items():
        picked = [
            item
            for item in items
            if (kind is None or getattr(item, "kind", None) == kind)
            and (severity is None or getattr(item, "severity", None) == severity)
        ]
        use = picked if (kind or severity) else items
        out[rid] = (len(use), _worst(use))
    return out


def _filter_caption(kind_code: str, sev_code: str) -> str:
    from app import ui_copy as ui

    if kind_code == "all":
        kind_label = "все"
    else:
        kind = KIND_CODES.get(kind_code) or ""
        kind_label = f"{_kind_emoji(kind)} {KIND_LABELS.get(kind, kind_code)}"
    sev_label = "любая" if sev_code == "all" else f"{_sev_emoji(SEV_CODES.get(sev_code) or '')} {sev_code}"
    return f"{ui.esc(kind_label)} · {ui.esc(sev_label)}"


def format_feedback_list(
    runs: list[Any],
    grouped: dict[int, list[Any]],
    *,
    total: int,
    page: int,
    page_size: int,
    kind_code: str,
    sev_code: str,
) -> str:
    from app import ui_copy as ui

    pages = max(1, (total + page_size - 1) // page_size) if total else 1
    lines = [
        f"<b>{ui.esc(ui.BTN_ADM_AGENT_FEEDBACK)}</b>",
        f"{page + 1}/{pages} · {_filter_caption(kind_code, sev_code)} · {total}",
    ]
    if not runs:
        lines.append("")
        lines.append("<i>Пока пусто.</i>")
        return "\n".join(lines)
    lines.append("")
    start = page * page_size
    for offset, run in enumerate(runs, start=1):
        notes = grouped.get(int(run.id), [])
        lines.append(format_run_line(run, notes, index=start + offset))
    text = "\n".join(lines)
    parts = split_feedback_messages(text)
    return parts[0] if parts else text


def _tool_names(run: Any) -> list[str]:
    try:
        steps = json.loads(getattr(run, "steps_json", None) or "[]")
    except json.JSONDecodeError:
        return []
    names: list[str] = []
    if not isinstance(steps, list):
        return names
    for step in steps:
        if not isinstance(step, dict):
            continue
        name = str(step.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def _section_quote(title: str, text: str | None) -> str:
    from app import ui_copy as ui

    body = str(text or "").strip()
    head = f"<b>{ui.esc(title)}</b>"
    if not body:
        return f"{head}\n<i>—</i>"
    return "\n".join([head, *_body_quotes(body)])


def format_feedback_detail_pages(run: Any, items: list[Any]) -> list[str]:
    """Detail screen, split into messages that stay under 4096 characters."""
    from app import ui_copy as ui

    when = format_msk(getattr(run, "created_at", None))
    who = ui.esc(getattr(run, "user_label", None) or getattr(run, "user_id", None) or "?")
    pin = int(getattr(run, "prompt_tokens", 0) or 0)
    pout = int(getattr(run, "output_tokens", 0) or 0)
    finish = getattr(run, "finish_reason", None)
    finish_bit = f" · finish <code>{ui.esc(finish)}</code>" if finish else ""
    tools = _tool_names(run)
    tool_line = " · ".join(f"<code>{ui.esc(name)}</code>" for name in tools[:16]) or "<i>—</i>"
    header_parts = [
        f"<b>Ход #{int(run.id)}</b>",
        f"{ui.esc(when)} МСК · {who} · {ui.esc(getattr(run, 'kind', None) or '?')}",
        "",
        _section_quote("Вопрос", getattr(run, "question", None)),
        "",
        _section_quote("Ответ", getattr(run, "final_text", None)),
        "",
        f"<b>Tools</b>\n{tool_line}",
        "",
        f"<b>Токены</b>\n{pin} in + {pout} out{finish_bit}",
    ]
    if getattr(run, "error", None):
        header_parts.extend(["", f"<b>Ошибка</b>\n{_quote(str(run.error), expandable=False)}"])
    header_parts.extend(["", f"<b>Заметки</b> · {len(items)}"])
    blocks: list[str] = ["\n".join(header_parts)]
    if not items:
        blocks.append("<i>Заметок нет.</i>")
    else:
        run_when = getattr(run, "created_at", None)
        for item in items:
            blocks.extend(format_note_blocks(item, when=run_when))
    pages = _pack_blocks(blocks, continuation=f"<b>Ход #{int(run.id)}</b> · ещё")
    return pages


def format_feedback_detail(run: Any, items: list[Any]) -> str:
    pages = format_feedback_detail_pages(run, items)
    return pages[0] if pages else ""


def _pack_blocks(blocks: list[str], *, continuation: str) -> list[str]:
    pages: list[str] = []
    buf = ""
    for block in blocks:
        piece = block.strip()
        if not piece:
            continue
        if len(piece) > _TG_LIMIT:
            if buf:
                pages.append(buf)
                buf = ""
            pages.extend(split_feedback_messages(piece, _TG_LIMIT))
            continue
        candidate = f"{buf}\n\n{piece}" if buf else piece
        if buf and len(candidate) > _TG_LIMIT:
            pages.append(buf)
            buf = f"{continuation}\n\n{piece}" if continuation else piece
            if len(buf) > _TG_LIMIT:
                pages.extend(split_feedback_messages(buf, _TG_LIMIT))
                buf = ""
        else:
            buf = candidate
    if buf:
        pages.append(buf)
    if len(pages) > 1:
        total = len(pages)
        pages = [f"{page}\n\n<i>{i}/{total}</i>" for i, page in enumerate(pages, 1)]
    return [page for page in pages if page and len(page) <= 4096] or pages


def format_feedback_aggregate(
    groups: list[dict[str, Any]], *, scanned: int, kind_code: str
) -> str:
    from app import ui_copy as ui

    caption = "все" if kind_code == "all" else _filter_caption(kind_code, "all")
    ordered = sorted(groups, key=lambda g: (-int(g.get("n") or 0), str(g.get("title") or "")))
    blocks = [
        f"<b>Частые</b>",
        f"{ui.esc(caption)} · записей {scanned}",
    ]
    if not ordered:
        blocks.append("<i>Пока пусто.</i>")
    for group in ordered[:12]:
        when = group.get("latest_at")
        card = "\n".join(format_note_blocks(group, when=when if isinstance(when, datetime) else None))
        runs = " ".join(f"#{rid}" for rid in (group.get("run_ids") or [])[:4])
        extra = f"\nходы {ui.esc(runs)}" if runs else ""
        blocks.append(f"<b>×{int(group.get('n') or 0)}</b>\n{card}{extra}")
    text = "\n\n".join(blocks)
    parts = split_feedback_messages(text)
    return parts[0] if parts else text


def format_feedback_digest(items: list[Any], *, period_label: str) -> str:
    """Short admin summary of new notes. Empty string when there is nothing to say."""
    from app import ui_copy as ui

    if not items:
        return ""
    counts: dict[str, int] = {}
    for item in items:
        kind = _item_fields(item)["kind"] or "note"
        counts[kind] = counts.get(kind, 0) + 1
    bits = [
        f"{_kind_emoji(kind)} {counts[kind]}"
        for kind in _COUNT_ORDER
        if counts.get(kind)
    ]
    blocks = [
        f"<b>Заметки · {ui.esc(period_label)}</b>",
        " · ".join(bits) or "—",
    ]
    serious = [
        item
        for item in items
        if _item_fields(item)["severity"] in {"high", "medium"}
    ][:5]
    shown = serious or list(items)[:5]
    if shown:
        blocks.append("<b>Главное</b>")
        for item in shown:
            fields = _item_fields(item)
            when = fields["when"] if isinstance(fields["when"], datetime) else None
            blocks.append("\n".join(format_note_blocks(item, when=when)[:1]))
    blocks.append("<i>Админка → Заметки агента</i>")
    text = "\n\n".join(blocks)
    parts = split_feedback_messages(text)
    return parts[0] if parts else ""


async def recent_feedback(session: AsyncSession, *, hours: int) -> list[Any]:
    from app.db.models import AgentRunFeedback

    rows = list(
        (
            await session.execute(
                select(AgentRunFeedback)
                .order_by(AgentRunFeedback.id.desc())
                .limit(300)
            )
        )
        .scalars()
        .all()
    )
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, hours))
    kept = []
    for row in rows:
        stamp = _as_utc(row.created_at)
        if stamp is not None and stamp >= cutoff:
            kept.append(row)
    return kept


async def send_admin_feedback_digest(bot: Any, settings: Any) -> None:
    """Optional push. No-op unless AGENT_FEEDBACK_DIGEST is daily or weekly."""
    mode = str(getattr(settings, "agent_feedback_digest", "off") or "off")
    if mode not in {"daily", "weekly"} or bot is None:
        return
    now_msk = datetime.now(_MSK)
    if mode == "weekly" and now_msk.weekday() != 0:
        return
    hours = 24 * 7 if mode == "weekly" else 24
    label = "7 дней" if mode == "weekly" else "сутки"
    try:
        from app.db.session import SessionLocal

        async with SessionLocal() as session:
            items = await recent_feedback(session, hours=hours)
        text = format_feedback_digest(items, period_label=label)
        if not text:
            return
        ids = list(getattr(settings, "admin_telegram_ids", None) or [])
        for tid in ids:
            try:
                await bot.send_message(int(tid), text)
            except Exception:
                logger.debug("feedback digest failed tg=%s", tid, exc_info=True)
    except Exception:
        logger.debug("feedback digest failed", exc_info=True)
