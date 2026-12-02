"""Coach status / request façade — multi-provider remote LLM."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any

from app.config import get_settings
from app.db.session import SessionLocal
from app.services.coach_prompts import (
    DATA_SCHEMA_RU,
    resolve_system_prompt,
    user_prompt_for,
)
from app.services.coach_usage import is_quota_exhausted, record_usage, usage_snapshot
from app.services.llm_providers import (
    generate_with_provider,
    get_active_provider_id,
    get_provider_spec,
    is_coach_enabled,
    provider_configured,
    providers_status_snapshot,
)

logger = logging.getLogger("gymflex.nn")


@dataclass
class CoachCallResult:
    """Full coach call outcome (text + truncation signals)."""

    text: str | None = None
    finish_reason: str | None = None
    output_tokens: int = 0
    max_tokens: int | None = None
    status: str = "error"
    error: str | None = None

    @property
    def truncated(self) -> bool:
        fr = (self.finish_reason or "").strip().upper()
        if fr in {"LENGTH", "MAX_TOKENS", "MAX_TOKENS_REACHED"}:
            return True
        # Tokenn / some OpenAI-compat proxies hard-cap ~3k even if we ask for more
        if self.output_tokens >= 2800:
            return True
        if self.max_tokens and self.output_tokens >= max(1, int(self.max_tokens) - 32):
            return True
        return False

_STATUS_TTL_SEC = 45.0
_status_cache: tuple[float, "NnStatus"] | None = None
_status_lock = asyncio.Lock()
_meta_cache: tuple[float, dict[str, Any]] | None = None
_META_TTL_SEC = 300.0

_live_cooldown: dict[int, float] = {}


class NnStatus(str, Enum):
    disabled = "disabled"
    offline = "offline"
    online = "online"


STATUS_LABELS = {
    NnStatus.disabled: "выключена",
    NnStatus.offline: "офлайн",
    NnStatus.online: "онлайн",
}


def status_label(status: NnStatus) -> str:
    return STATUS_LABELS.get(status, status.value)


def invalidate_status_cache() -> None:
    global _status_cache
    _status_cache = None


def live_cooldown_remaining(user_id: int) -> float:
    deadline = _live_cooldown.get(user_id)
    if not deadline:
        return 0.0
    left = deadline - time.monotonic()
    if left <= 0:
        _live_cooldown.pop(user_id, None)
        return 0.0
    return left


def mark_live_cooldown(user_id: int) -> None:
    settings = get_settings()
    _live_cooldown[user_id] = time.monotonic() + float(
        settings.coach_live_cooldown_sec or 90
    )


def peek_nn_status() -> NnStatus | None:
    """Return cached status only — never hits network/DB. For workout hot paths."""
    if _status_cache and time.monotonic() - _status_cache[0] < _STATUS_TTL_SEC:
        return _status_cache[1]
    return None


async def coach_button_visible() -> bool:
    """Show coach button without blocking on provider ping.

    Uses TTL cache when fresh; otherwise assumes online if coach is enabled so
    weight/reps keyboards stay snappy mid-workout.
    """
    cached = peek_nn_status()
    if cached is not None:
        return cached == NnStatus.online
    settings = get_settings()
    if not settings.nn_enabled:
        return False
    try:
        if not await is_coach_enabled():
            return False
    except Exception:
        return False
    # Stale/missing cache: do not await ping_provider here (can stall buttons).
    return True


async def get_nn_status(*, force: bool = False) -> NnStatus:
    """Never raises. Uses a short TTL cache."""
    global _status_cache
    settings = get_settings()
    if not settings.nn_enabled:
        return NnStatus.disabled
    try:
        if not await is_coach_enabled():
            return NnStatus.disabled
    except Exception:
        logger.debug("coach_enabled check failed", exc_info=True)

    now = time.monotonic()
    if not force and _status_cache and now - _status_cache[0] < _STATUS_TTL_SEC:
        return _status_cache[1]

    async with _status_lock:
        now = time.monotonic()
        if not force and _status_cache and now - _status_cache[0] < _STATUS_TTL_SEC:
            return _status_cache[1]
        # Re-check toggle inside lock (admin may have flipped it)
        try:
            if not await is_coach_enabled():
                status = NnStatus.disabled
                _status_cache = (time.monotonic(), status)
                return status
        except Exception:
            pass
        status = await _resolve_status()
        _status_cache = (time.monotonic(), status)
        return status


async def _resolve_status() -> NnStatus:
    try:
        async with SessionLocal() as session:
            exhausted, reason = await is_quota_exhausted(session)
            if exhausted:
                logger.info("Coach soft-blocked (%s)", reason)
                return NnStatus.offline
            pid = await get_active_provider_id(session)
    except Exception:
        logger.debug("Quota/provider resolve failed", exc_info=True)
        pid = await get_active_provider_id()

    spec = get_provider_spec(pid)
    if spec is None or not provider_configured(spec):
        return NnStatus.offline

    from app.services.llm_providers import ping_provider

    try:
        ok = await ping_provider(spec)
    except Exception:
        ok = False
    return NnStatus.online if ok else NnStatus.offline


async def fetch_nn_meta(*, force: bool = False) -> dict[str, Any]:
    global _meta_cache
    now = time.monotonic()
    if not force and _meta_cache and now - _meta_cache[0] < _META_TTL_SEC:
        return _meta_cache[1]

    pid = await get_active_provider_id()
    spec = get_provider_spec(pid)
    system = await resolve_system_prompt()
    data = {
        "system_prompt": system,
        "data_schema_ru": DATA_SCHEMA_RU,
        "model": spec.model if spec else "?",
        "provider": pid,
        "max_history": 12,
    }
    _meta_cache = (time.monotonic(), data)
    return data


async def fetch_nn_load() -> dict[str, Any] | None:
    """Admin usage + provider status. Never raises."""
    settings = get_settings()
    try:
        async with SessionLocal() as session:
            snap = await usage_snapshot(session)
            active = await get_active_provider_id(session)
            manual_on = await is_coach_enabled(session)
        providers = await providers_status_snapshot()
        status = await get_nn_status(force=True)
        active_spec = get_provider_spec(active)
        snap["status"] = status.value
        snap["provider"] = active
        snap["provider_label"] = active_spec.label if active_spec else active
        snap["model"] = active_spec.model if active_spec else settings.gemini_model
        snap["key_configured"] = bool(
            active_spec and provider_configured(active_spec)
        )
        snap["providers"] = providers
        snap["coach_enabled"] = manual_on
        snap["env_nn_enabled"] = bool(settings.nn_enabled)
        from app.services.ai_digests import digest_schedule_snapshot

        snap["digest_schedule"] = digest_schedule_snapshot(settings)
        return snap
    except Exception as exc:
        logger.warning("Coach usage snapshot failed: %s", exc)
        return {
            "provider": "?",
            "model": settings.gemini_model,
            "status": "error",
            "error": str(exc)[:200],
            "key_configured": False,
            "day_req": 0,
            "day_tok_in": 0,
            "day_tok_out": 0,
            "day_429": 0,
            "by_kind": {},
            "rpm": 0,
            "rpd_limit": settings.gemini_rpd_limit,
            "rpm_limit": settings.gemini_rpm_limit,
            "history": [],
            "last_429": None,
            "providers": [],
            "coach_enabled": False,
            "env_nn_enabled": bool(settings.nn_enabled),
        }


async def request_coach(
    *,
    kind: str,
    athlete: dict[str, Any],
    focus: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
    user_id: int | None = None,
    user_label: str | None = None,
    locale: str = "ru",
    max_tokens: int | None = None,
    question: str | None = None,
    recent_screen: list[dict[str, Any]] | None = None,
    group_chat_id: int | None = None,
) -> str | None:
    """Generate coach text via active LLM provider. Never raises."""
    call = await request_coach_detailed(
        kind=kind,
        athlete=athlete,
        focus=focus,
        history=history,
        user_id=user_id,
        user_label=user_label,
        locale=locale,
        max_tokens=max_tokens,
        question=question,
        recent_screen=recent_screen,
        group_chat_id=group_chat_id,
    )
    return call.text if call and call.status == "ok" else None


async def request_coach_detailed(
    *,
    kind: str,
    athlete: dict[str, Any],
    focus: dict[str, Any] | None = None,
    history: list[dict[str, str]] | None = None,
    user_id: int | None = None,
    user_label: str | None = None,
    locale: str = "ru",
    max_tokens: int | None = None,
    question: str | None = None,
    recent_screen: list[dict[str, Any]] | None = None,
    group_chat_id: int | None = None,
) -> CoachCallResult:
    """Like request_coach, but also returns finish_reason / truncation flags."""
    empty = CoachCallResult(status="error")
    settings = get_settings()
    if not settings.nn_enabled:
        return empty
    try:
        if not await is_coach_enabled():
            return empty
    except Exception:
        return empty

    pid = await get_active_provider_id()
    spec = get_provider_spec(pid)
    if spec is None or not provider_configured(spec):
        return empty

    # Prefer explicit group_chat_id early for quota + persona
    gcid_pre = group_chat_id
    if gcid_pre is None and isinstance(athlete, dict):
        raw_g = athlete.get("group_chat_id") or athlete.get("group_chat_db_id")
        try:
            gcid_pre = int(raw_g) if raw_g is not None else None
        except (TypeError, ValueError):
            gcid_pre = None
    try:
        async with SessionLocal() as session:
            exhausted, reason = await is_quota_exhausted(session)
            if exhausted:
                await record_usage(
                    session,
                    status="error",
                    kind=kind,
                    provider=pid,
                    user_id=user_id,
                    user_label=user_label,
                    error=f"soft_block:{reason}",
                    quota_id="soft_block",
                    quota_value=reason,
                )
                invalidate_status_cache()
                return CoachCallResult(
                    status="error",
                    error=f"soft_block:{reason}",
                )
            from app.services.ai_quota import check_quota, resolve_crew_id_for_group

            crew_pre = await resolve_crew_id_for_group(session, gcid_pre)
            ok_ai, ai_reason, _snap = await check_quota(
                session,
                kind=kind,
                user_id=user_id,
                group_chat_id=gcid_pre,
                crew_id=crew_pre,
            )
            if not ok_ai:
                await record_usage(
                    session,
                    status="error",
                    kind=kind,
                    provider=pid,
                    user_id=user_id,
                    crew_id=crew_pre,
                    user_label=user_label,
                    error=f"soft_block:{ai_reason}",
                    quota_id="soft_block",
                    quota_value=ai_reason,
                )
                invalidate_status_cache()
                return CoachCallResult(
                    status="error",
                    error="soft_block:ai_quota",
                )
    except Exception:
        logger.debug("Pre-flight quota check failed", exc_info=True)

    try:
        # Keep today/schedule at the front of serialized JSON (truncation cuts the tail).
        payload = athlete
        if isinstance(athlete, dict) and (
            "today" in athlete or "schedule" in athlete
        ):
            head_keys = ("kind", "today", "schedule", "window_days", "user")
            ordered: dict[str, Any] = {}
            for k in head_keys:
                if k in athlete:
                    ordered[k] = athlete[k]
            for k, v in athlete.items():
                if k not in ordered:
                    ordered[k] = v
            payload = ordered
        athlete_json = json.dumps(payload, ensure_ascii=False, default=str)
    except Exception:
        athlete_json = str(athlete)
    if len(athlete_json) > 28_000:
        athlete_json = athlete_json[:27_990] + "…"

    user_text = await user_prompt_for(
        kind,
        athlete_json,
        focus or {},
        locale=locale,
        question=question,
        recent_screen=recent_screen if kind == "chat" else None,
    )
    # Calendar banner outside JSON — survives truncation and history noise
    if isinstance(athlete, dict) and isinstance(athlete.get("today"), dict):
        t = athlete["today"]
        tpl = t.get("tpl") or ("отдых" if t.get("rest") else "?")
        user_text = (
            f"Календарь СЕЙЧАС (истина): {t.get('date')} · wd={t.get('wd')} · "
            f"{tpl}. Это сегодня. НЕ путай с датой последней sessions[].\n"
            + user_text
        )

    soft_ask_id: int | None = None
    if user_id is not None:
        try:
            from app.services.coach_soft_ask import (
                format_soft_ask_block,
                pick_soft_ask_for_user,
            )

            async with SessionLocal() as session:
                picked = await pick_soft_ask_for_user(session, user_id, kind=kind)
            if picked and picked.instruction:
                soft_ask_id = picked.id
                user_text = user_text + format_soft_ask_block(picked.instruction)
        except Exception:
            logger.debug("soft_ask pick failed", exc_info=True)

    hist = history or []
    if kind in {
        "session",
        "live_set",
        "session_group",
        "week_group",
        "week_plan",
        "program_review",
        "article",
        "machine_card",
        "program_proposal",
    }:
        hist = []
    else:
        asst_cap = 600 if kind == "chat" else 400
        trimmed: list[dict[str, str]] = []
        for turn in hist:
            role = turn.get("role") or "user"
            content = (turn.get("content") or "").strip()
            if role == "assistant" and len(content) > asst_cap:
                content = content[: asst_cap - 3] + "…"
            if content:
                trimmed.append({"role": role, "content": content})
        hist = trimmed

    tokens = max_tokens
    if tokens is None and kind == "week_plan":
        tokens = 4096
    elif tokens is None and kind == "article":
        tokens = 4096
    elif tokens is None and kind == "program_proposal":
        tokens = 800
    elif tokens is None and kind == "program_review":
        tokens = 2048
    elif tokens is None and kind in {
        "session",
        "session_group",
        "week",
        "week_group",
        "exercise",
        "month",
        "chat",
        "chat_group",
    }:
        tokens = 3072
    elif tokens is None and kind == "live_set":
        tokens = 1536

    from app.services.coach_prompts import resolve_system_prompt_for

    gcid = gcid_pre
    system = await resolve_system_prompt_for(
        kind, user_id=user_id, group_chat_id=gcid
    )
    model_override = None
    if kind == "program_review":
        model_override = (settings.program_review_model or "").strip() or None
    used_pid, result = await generate_with_provider(
        provider_id=pid,
        system=system,
        user_text=user_text,
        history=hist,
        max_tokens=tokens,
        model=model_override,
    )

    req_payload = user_text
    if hist:
        bits = []
        for turn in hist:
            role = (turn.get("role") or "user")[:9]
            content = (turn.get("content") or "").strip()
            if content:
                bits.append(f"[{role}] {content}")
        if bits:
            req_payload = (
                "--- dialog ---\n"
                + "\n".join(bits)
                + "\n--- prompt ---\n"
                + user_text
            )
    resp_payload = (result.text or "").strip() if result.status == "ok" else None
    if result.status != "ok" and result.error:
        resp_payload = f"[error] {result.error}"

    try:
        async with SessionLocal() as session:
            quota_cost = 0
            if used_pid == "tokenn" and result.status == "ok":
                try:
                    from app.services.coach_usage import measure_tokenn_quota_cost

                    quota_cost, _ = await measure_tokenn_quota_cost(session)
                except Exception:
                    logger.debug("Tokenn quota cost measure failed", exc_info=True)
            from app.services.ai_quota import GROUP_QUOTA_KINDS, resolve_crew_id_for_group

            crew_log = None
            if (kind or "") in GROUP_QUOTA_KINDS:
                crew_log = await resolve_crew_id_for_group(session, gcid)
            await record_usage(
                session,
                status=result.status,
                kind=kind,
                provider=used_pid,
                user_id=user_id,
                crew_id=crew_log,
                user_label=user_label,
                duration_sec=result.duration_sec,
                prompt_tokens=result.prompt_tokens,
                output_tokens=result.output_tokens,
                quota_cost=quota_cost,
                request_text=req_payload,
                response_text=resp_payload,
                error=result.error,
                quota_id=result.quota_id,
                quota_value=result.quota_value,
                finish_reason=result.finish_reason,
            )
    except Exception:
        logger.exception("Usage log failed")

    if result.status != "ok":
        invalidate_status_cache()
        return CoachCallResult(
            status=result.status,
            finish_reason=result.finish_reason,
            output_tokens=result.output_tokens,
            max_tokens=tokens,
            error=result.error,
        )

    text_out = (result.text or "").strip() or None
    if soft_ask_id is not None and user_id is not None and text_out:
        try:
            from app.services.coach_soft_ask import mark_soft_ask_seen

            async with SessionLocal() as session:
                await mark_soft_ask_seen(
                    session,
                    ask_id=soft_ask_id,
                    user_id=user_id,
                    kind=kind,
                    reply_excerpt=text_out,
                )
        except Exception:
            logger.debug("soft_ask mark seen failed", exc_info=True)

    if kind == "live_set" and user_id is not None:
        mark_live_cooldown(user_id)

    return CoachCallResult(
        text=text_out,
        status="ok",
        finish_reason=result.finish_reason,
        output_tokens=result.output_tokens,
        max_tokens=tokens,
    )
