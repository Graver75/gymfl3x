"""Coach LLM provider registry: Gemini + OpenAI-compatible presets."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.db.models import AppSetting
from app.db.session import SessionLocal
from app.services.gemini_client import GeminiResult, generate_content, ping_gemini
from app.services.llm_retry import completion_timeout_sec
from app.services.openai_llm import chat_completions, ping_openai_compatible

logger = logging.getLogger("gymflex.llm_providers")

SETTING_PROVIDER = "coach_provider"
SETTING_ENABLED = "coach_enabled"
SETTING_TOKENN_API_KEY = "tokenn_api_key_override"  # legacy single override
SETTING_TOKENN_API_KEYS = "tokenn_api_keys"  # JSON list of DB-managed extras
SETTING_TOKENN_ACTIVE_FP = "tokenn_active_key_fp"
SETTING_TOKENN_MODEL = "tokenn_model_override"
SETTING_TOKENN_WEB = "tokenn_web"
SETTING_TOKENN_THINKING = "tokenn_thinking"

# Text-suffix ladder only. medium is the floor (no suffix).
# low/off are not Tokenn text commands. gemini-3.7-flash also cannot turn
# thinking off: Google accepts low/medium/high for that model and rejects
# budget 0 / "minimal". This gateway is not documented to forward
# reasoning_effort or thinking_level, and an unknown field can 400 the
# whole coach turn, so those levels collapse to medium.
TOKENN_THINKING_LEVELS = ("medium", "high", "x-high")
TOKENN_THINKING_FLOOR = "medium"
# Chat coach is pinned here: the lowest level the gateway actually exposes.
CHAT_COACH_THINKING = TOKENN_THINKING_FLOOR
_THINKING_SUFFIX = {
    "high": "think_hard",
    "x-high": "ultrathink",
}

# Preset ids used in admin UI and DB
PROVIDER_GEMINI = "gemini"
PROVIDER_DEEPSEEK = "deepseek"
PROVIDER_QWEN = "qwen"
PROVIDER_TOKENN = "tokenn"

PROVIDER_LABELS = {
    PROVIDER_GEMINI: "Gemini",
    PROVIDER_DEEPSEEK: "DeepSeek",
    PROVIDER_QWEN: "Qwen",
    PROVIDER_TOKENN: "Tokenn",
}

# Process cache for Tokenn key pool (DB extras + active fp)
_tokenn_key_cache_loaded = False
_tokenn_db_keys: list[str] = []
_tokenn_legacy_override: str | None = None
_tokenn_active_fp: str | None = None

# Tokenn request opts cache (model / web / thinking)
_tokenn_opts_loaded = False
_tokenn_model_override: str | None = None
_tokenn_web: bool = False
_tokenn_thinking: str = "medium"

# Dynamic /models list cache (after live probe)
_tokenn_models_cache: tuple[float, list[str]] | None = None
_TOKENN_MODELS_TTL_SEC = 900.0  # probed list — 15 min
_TOKENN_PROBE_CONCURRENCY = 2
_TOKENN_PROBE_TIMEOUT = 25.0
_TOKENN_PROBE_GAP_SEC = 0.35

# Preferred order in admin picker (still only if /models + probe OK)
TOKENN_MODEL_ALLOWLIST: tuple[str, ...] = (
    "claude-opus-5",
    "claude-opus-4-8",
    "claude-sonnet-5",
    "claude-opus-4-6",
    "gpt-6.1-sol",
    "gpt-6-sol",
    "gpt-5.6-sol",
    "codex-5.3",
    "gpt-5.5",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.1-pro-preview",
)


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    label: str
    kind: str  # gemini | openai
    api_key: str
    model: str
    base_url: str = ""
    supports_tools: bool = True


# Runtime cache: provider_id → (deadline_monotonic, supports)
_tools_support_cache: dict[str, tuple[float, bool]] = {}
_TOOLS_FAIL_TTL_SEC = 600.0


def mask_api_key(key: str | None) -> str:
    raw = (key or "").strip()
    if not raw:
        return "—"
    if len(raw) <= 14:
        return raw[:3] + "…" + raw[-2:]
    return f"{raw[:10]}…{raw[-6:]}"


def tokenn_key_fp(key: str) -> str:
    return hashlib.sha256((key or "").strip().encode("utf-8")).hexdigest()[:12]


def _split_keys_blob(raw: str | None) -> list[str]:
    if not raw:
        return []
    parts = re.split(r"[\s,;]+", raw.strip())
    return [p.strip() for p in parts if p.strip()]


def _dedupe_keys(keys: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for k in keys:
        k = (k or "").strip()
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(k)
    return out


def _parse_db_keys_json(raw: str | None) -> list[str]:
    text = (raw or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return _split_keys_blob(text)
    if isinstance(data, list):
        return _dedupe_keys([str(x) for x in data])
    if isinstance(data, str):
        return _split_keys_blob(data)
    return []


def tokenn_key_pool(settings: Settings | None = None) -> list[str]:
    """Ordered unique Tokenn keys: env primary, TOKENN_API_KEYS, DB extras, legacy override."""
    s = settings or get_settings()
    keys: list[str] = []
    primary = (s.tokenn_api_key or "").strip()
    if primary:
        keys.append(primary)
    keys.extend(_split_keys_blob(getattr(s, "tokenn_api_keys", None) or ""))
    if _tokenn_key_cache_loaded:
        keys.extend(_tokenn_db_keys)
        if _tokenn_legacy_override:
            keys.append(_tokenn_legacy_override)
    return _dedupe_keys(keys)


def effective_tokenn_api_key(settings: Settings | None = None) -> str:
    """Active Tokenn key from pool (by fingerprint), else first in pool."""
    pool = tokenn_key_pool(settings)
    if not pool:
        return ""
    fp = _tokenn_active_fp if _tokenn_key_cache_loaded else None
    if fp:
        for k in pool:
            if tokenn_key_fp(k) == fp:
                return k
    return pool[0]


def tokenn_key_source() -> str:
    """Where the *active* key comes from: env | db | pool."""
    active = effective_tokenn_api_key()
    if not active:
        return "env"
    s = get_settings()
    if active == (s.tokenn_api_key or "").strip():
        return "env"
    extras = set(_split_keys_blob(getattr(s, "tokenn_api_keys", None) or ""))
    if active in extras:
        return "env"
    if _tokenn_key_cache_loaded and (
        active in _tokenn_db_keys or active == _tokenn_legacy_override
    ):
        return "db"
    return "pool"


def tokenn_keys_snapshot(settings: Settings | None = None) -> list[dict[str, Any]]:
    """Masked pool entries for admin UI."""
    s = settings or get_settings()
    pool = tokenn_key_pool(s)
    active = effective_tokenn_api_key(s)
    primary = (s.tokenn_api_key or "").strip()
    env_extras = set(_split_keys_blob(getattr(s, "tokenn_api_keys", None) or ""))
    db_set = set(_tokenn_db_keys) | (
        {_tokenn_legacy_override} if _tokenn_legacy_override else set()
    )
    out: list[dict[str, Any]] = []
    for k in pool:
        if k == primary:
            src = "env"
        elif k in env_extras:
            src = "env"
        elif k in db_set:
            src = "db"
        else:
            src = "pool"
        out.append(
            {
                "fp": tokenn_key_fp(k),
                "mask": mask_api_key(k),
                "source": src,
                "active": k == active,
                "removable": k in db_set,
            }
        )
    return out


async def _persist_setting(session: AsyncSession, key: str, value: str) -> None:
    row = await session.get(AppSetting, key)
    if row is None:
        session.add(AppSetting(key=key, value=value))
    else:
        row.value = value


async def reload_tokenn_api_key_cache(session: AsyncSession | None = None) -> str:
    """Load DB pool + active fp into process cache. Returns effective key."""
    global _tokenn_key_cache_loaded, _tokenn_db_keys, _tokenn_legacy_override
    global _tokenn_active_fp

    async def _load(s: AsyncSession) -> tuple[list[str], str | None, str | None]:
        keys_row = await s.get(AppSetting, SETTING_TOKENN_API_KEYS)
        legacy = await s.get(AppSetting, SETTING_TOKENN_API_KEY)
        fp_row = await s.get(AppSetting, SETTING_TOKENN_ACTIVE_FP)
        db_keys = _parse_db_keys_json(keys_row.value if keys_row else None)
        override = None
        if legacy and (legacy.value or "").strip():
            override = legacy.value.strip()
        fp = (fp_row.value or "").strip() if fp_row else None
        return db_keys, override, fp or None

    if session is not None:
        db_keys, override, fp = await _load(session)
    else:
        async with SessionLocal() as s:
            db_keys, override, fp = await _load(s)
    _tokenn_db_keys = list(db_keys)
    _tokenn_legacy_override = override
    _tokenn_active_fp = fp
    _tokenn_key_cache_loaded = True
    return effective_tokenn_api_key()


async def _save_db_keys(session: AsyncSession, keys: list[str]) -> None:
    global _tokenn_db_keys
    clean = _dedupe_keys(keys)
    await _persist_setting(session, SETTING_TOKENN_API_KEYS, json.dumps(clean))
    _tokenn_db_keys = clean


async def set_active_tokenn_key(session: AsyncSession, api_key: str) -> str:
    """Mark key as active (must be in pool)."""
    global _tokenn_active_fp, _tokenn_key_cache_loaded
    key = (api_key or "").strip()
    pool = tokenn_key_pool()
    if key not in pool:
        # Ensure cache loaded then retry
        await reload_tokenn_api_key_cache(session)
        pool = tokenn_key_pool()
    if key not in pool:
        raise ValueError("key not in tokenn pool")
    fp = tokenn_key_fp(key)
    await _persist_setting(session, SETTING_TOKENN_ACTIVE_FP, fp)
    await session.commit()
    _tokenn_active_fp = fp
    _tokenn_key_cache_loaded = True
    logger.info("Tokenn active key → %s", mask_api_key(key))
    return key


async def add_tokenn_api_key(
    session: AsyncSession, api_key: str, *, make_active: bool = True
) -> str:
    """Add key to DB pool; optionally make it active."""
    global _tokenn_key_cache_loaded
    value = (api_key or "").strip()
    if not value:
        raise ValueError("empty key")
    await reload_tokenn_api_key_cache(session)
    keys = list(_tokenn_db_keys)
    if value not in keys:
        keys.append(value)
    await _save_db_keys(session, keys)
    # Clear legacy single-override if it duplicates (keep pool as source of truth)
    legacy = await session.get(AppSetting, SETTING_TOKENN_API_KEY)
    if legacy is not None and (legacy.value or "").strip() == value:
        legacy.value = ""
        global _tokenn_legacy_override
        _tokenn_legacy_override = None
    if make_active:
        await set_active_tokenn_key(session, value)
    else:
        await session.commit()
    _tokenn_key_cache_loaded = True
    return effective_tokenn_api_key()


async def remove_tokenn_api_key(session: AsyncSession, api_key_or_fp: str) -> str:
    """Remove a DB-managed key (by raw key or fingerprint). Env keys cannot be removed."""
    global _tokenn_legacy_override, _tokenn_active_fp
    await reload_tokenn_api_key_cache(session)
    target = (api_key_or_fp or "").strip()
    if not target:
        return effective_tokenn_api_key()

    def _match(k: str) -> bool:
        return k == target or tokenn_key_fp(k) == target

    new_db = [k for k in _tokenn_db_keys if not _match(k)]
    await _save_db_keys(session, new_db)
    if _tokenn_legacy_override and _match(_tokenn_legacy_override):
        legacy = await session.get(AppSetting, SETTING_TOKENN_API_KEY)
        if legacy is not None:
            legacy.value = ""
        _tokenn_legacy_override = None
    pool = tokenn_key_pool()
    if _tokenn_active_fp and not any(tokenn_key_fp(k) == _tokenn_active_fp for k in pool):
        if pool:
            await set_active_tokenn_key(session, pool[0])
        else:
            await _persist_setting(session, SETTING_TOKENN_ACTIVE_FP, "")
            _tokenn_active_fp = None
            await session.commit()
    else:
        await session.commit()
    return effective_tokenn_api_key()


async def set_tokenn_api_key(session: AsyncSession, api_key: str | None) -> str:
    """Legacy: set key as DB pool entry + active, or clear all DB keys to .env-only."""
    global _tokenn_legacy_override, _tokenn_active_fp, _tokenn_db_keys
    value = (api_key or "").strip()
    if not value:
        await _save_db_keys(session, [])
        legacy = await session.get(AppSetting, SETTING_TOKENN_API_KEY)
        if legacy is not None:
            legacy.value = ""
        await _persist_setting(session, SETTING_TOKENN_ACTIVE_FP, "")
        _tokenn_legacy_override = None
        _tokenn_active_fp = None
        await session.commit()
        return effective_tokenn_api_key()
    return await add_tokenn_api_key(session, value, make_active=True)


def is_tokenn_quota_error(result: GeminiResult | None) -> bool:
    """True when Tokenn response looks like billing/quota exhaustion."""
    if result is None:
        return False
    if result.status == "429":
        return True
    err = (result.error or "").lower()
    if not err:
        return False
    needles = (
        "402",
        "quota",
        "insufficient",
        "prepayment",
        "balance",
        "remain_quota",
        "no available",
        "billing",
        "top up",
        "topup",
        "exhausted",
    )
    return any(n in err for n in needles)


async def rotate_tokenn_key_if_needed(
    session: AsyncSession | None = None,
    *,
    exhausted_key: str | None = None,
    prefer_positive_remain: bool = True,
) -> str | None:
    """Pick next pool key with remain_quota > 0 (or any other key if balance unknown).

    Returns the new active key, or None if nowhere to rotate.
    """
    from app.services.openai_llm import fetch_remain_quota

    async def _run(s: AsyncSession) -> str | None:
        await reload_tokenn_api_key_cache(s)
        pool = tokenn_key_pool()
        if len(pool) < 2:
            return None
        current = (exhausted_key or effective_tokenn_api_key() or "").strip()
        try:
            start = pool.index(current) if current in pool else -1
        except ValueError:
            start = -1
        settings = get_settings()
        base = (settings.tokenn_base_url or "https://api.tokenn.pro/v1").rstrip("/")
        fallback: str | None = None
        for i in range(1, len(pool)):
            candidate = pool[(start + i) % len(pool)]
            if prefer_positive_remain:
                remain = await fetch_remain_quota(
                    api_key=candidate, base_url=base, timeout=5.0
                )
                if remain is None:
                    if fallback is None:
                        fallback = candidate
                    continue
                if remain <= 0:
                    logger.info(
                        "Tokenn skip exhausted key %s remain=%s",
                        mask_api_key(candidate),
                        remain,
                    )
                    continue
                await set_active_tokenn_key(s, candidate)
                return candidate
            await set_active_tokenn_key(s, candidate)
            return candidate
        if fallback:
            await set_active_tokenn_key(s, fallback)
            return fallback
        return None

    if session is not None:
        return await _run(session)
    async with SessionLocal() as s:
        return await _run(s)


async def _with_tokenn_key_failover(
    call: Callable[[str], Awaitable[GeminiResult]],
) -> GeminiResult:
    """Try active key; on quota error walk the pool once (no second lap)."""
    pool = tokenn_key_pool()
    if not pool:
        return GeminiResult(status="error", error="tokenn key empty")
    tried: set[str] = set()
    key = effective_tokenn_api_key() or pool[0]
    last = GeminiResult(status="error", error="tokenn failover exhausted")
    while key and key not in tried:
        tried.add(key)
        last = await call(key)
        if last.status == "ok" or not is_tokenn_quota_error(last):
            return last
        if len(pool) < 2 or len(tried) >= len(pool):
            break
        logger.warning(
            "Tokenn quota on %s (%s); rotating",
            mask_api_key(key),
            (last.error or last.status or "")[:120],
        )
        nxt = await rotate_tokenn_key_if_needed(exhausted_key=key)
        if not nxt or nxt in tried:
            break
        key = nxt
    return last


def normalize_tokenn_thinking(raw: str | None) -> str:
    level = (raw or "medium").strip().lower()
    if level in {"x-high", "xhigh", "x_high", "ultra", "ultrathink"}:
        return "x-high"
    if level in {"high", "think_hard", "hard"}:
        return "high"
    # low / off / min / none have no suffix and no verified request field.
    return "medium"


def chat_coach_thinking(kind: str | None) -> str | None:
    """Thinking override for an agent turn.

    DM and group chat stay on ``medium`` (no suffix), the Tokenn floor.
    ``None`` keeps the admin-selected level (admin chat, other tasks).
    """
    if (kind or "").strip().lower() in {"chat", "chat_group"}:
        return CHAT_COACH_THINKING
    return None


def apply_tokenn_thinking_suffix(text: str, level: str | None) -> str:
    """Append Tokenn gateway thinking keyword to user text (idempotent)."""
    body = text or ""
    lvl = normalize_tokenn_thinking(level)
    suffix = _THINKING_SUFFIX.get(lvl)
    if not suffix:
        # medium: strip known suffixes if present so we don't keep high forever
        stripped = body.rstrip()
        for s in _THINKING_SUFFIX.values():
            if stripped.endswith(s):
                stripped = stripped[: -len(s)].rstrip()
        return stripped
    stripped = body.rstrip()
    for s in _THINKING_SUFFIX.values():
        if stripped.endswith(s):
            stripped = stripped[: -len(s)].rstrip()
    if stripped.endswith(suffix):
        return stripped
    if not stripped:
        return suffix
    return f"{stripped} {suffix}"


def _apply_thinking_to_messages(
    messages: list[dict[str, Any]], level: str
) -> list[dict[str, Any]]:
    """Copy messages; suffix only the last plain-string user content.

    medium strips think_hard / ultrathink so the chat-coach floor is a
    request with no thinking keyword.
    """
    out = [dict(m) for m in messages]
    for i in range(len(out) - 1, -1, -1):
        msg = out[i]
        if (msg.get("role") or "") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, str):
            out[i] = {**msg, "content": apply_tokenn_thinking_suffix(content, level)}
            break
        if isinstance(content, list):
            parts = list(content)
            for j in range(len(parts) - 1, -1, -1):
                part = parts[j]
                if isinstance(part, dict) and part.get("type") == "text":
                    parts[j] = {
                        **part,
                        "text": apply_tokenn_thinking_suffix(
                            str(part.get("text") or ""), level
                        ),
                    }
                    out[i] = {**msg, "content": parts}
                    return out
            break
    return out


async def reload_tokenn_opts_cache(session: AsyncSession | None = None) -> dict[str, Any]:
    """Load model/web/thinking overrides from DB into process cache."""
    global _tokenn_opts_loaded, _tokenn_model_override, _tokenn_web, _tokenn_thinking

    async def _load(s: AsyncSession) -> tuple[str | None, bool, str]:
        m = await s.get(AppSetting, SETTING_TOKENN_MODEL)
        w = await s.get(AppSetting, SETTING_TOKENN_WEB)
        t = await s.get(AppSetting, SETTING_TOKENN_THINKING)
        model = (m.value or "").strip() if m and m.value else None
        web_raw = (w.value or "").strip().lower() if w and w.value else "0"
        web = web_raw in {"1", "true", "yes", "on"}
        thinking = normalize_tokenn_thinking(t.value if t else None)
        return model or None, web, thinking

    if session is not None:
        model, web, thinking = await _load(session)
    else:
        async with SessionLocal() as s:
            model, web, thinking = await _load(s)
    _tokenn_model_override = model
    _tokenn_web = web
    _tokenn_thinking = thinking
    _tokenn_opts_loaded = True
    return get_tokenn_request_opts()


def effective_tokenn_model(settings: Settings | None = None) -> str:
    s = settings or get_settings()
    env_model = (s.tokenn_model or "gemini-3.7-flash").strip()
    if _tokenn_opts_loaded and _tokenn_model_override:
        return _tokenn_model_override
    return env_model


def get_tokenn_request_opts(settings: Settings | None = None) -> dict[str, Any]:
    """Current Tokenn request options (model, web, thinking)."""
    s = settings or get_settings()
    return {
        "model": effective_tokenn_model(s),
        "web": bool(_tokenn_web) if _tokenn_opts_loaded else False,
        "thinking": (
            normalize_tokenn_thinking(_tokenn_thinking)
            if _tokenn_opts_loaded
            else "medium"
        ),
    }


async def set_tokenn_model(session: AsyncSession, model: str | None) -> str:
    global _tokenn_model_override, _tokenn_opts_loaded
    value = (model or "").strip()
    await _persist_setting(session, SETTING_TOKENN_MODEL, value)
    await session.commit()
    _tokenn_model_override = value or None
    _tokenn_opts_loaded = True
    return effective_tokenn_model()


async def set_tokenn_web(session: AsyncSession, enabled: bool) -> bool:
    global _tokenn_web, _tokenn_opts_loaded
    await _persist_setting(session, SETTING_TOKENN_WEB, "1" if enabled else "0")
    await session.commit()
    _tokenn_web = bool(enabled)
    _tokenn_opts_loaded = True
    return _tokenn_web


async def set_tokenn_thinking(session: AsyncSession, level: str) -> str:
    global _tokenn_thinking, _tokenn_opts_loaded
    lvl = normalize_tokenn_thinking(level)
    await _persist_setting(session, SETTING_TOKENN_THINKING, lvl)
    await session.commit()
    _tokenn_thinking = lvl
    _tokenn_opts_loaded = True
    return _tokenn_thinking


def _parse_tokenn_model_ids(body: Any) -> list[str]:
    ids: list[str] = []
    data = body.get("data") if isinstance(body, dict) else None
    if isinstance(data, list):
        src = data
    elif isinstance(body, list):
        src = body
    else:
        src = []
    for item in src:
        if isinstance(item, dict):
            mid = str(item.get("id") or "").strip()
            if mid:
                ids.append(mid)
        elif isinstance(item, str) and item.strip():
            ids.append(item.strip())
    seen: set[str] = set()
    out: list[str] = []
    for mid in ids:
        k = mid.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(mid)
    return out


def _order_tokenn_models(models: list[str]) -> list[str]:
    """Allowlist order first, then the rest A–Z."""
    by_lower = {m.lower(): m for m in models}
    ordered: list[str] = []
    used: set[str] = set()
    for pref in TOKENN_MODEL_ALLOWLIST:
        hit = by_lower.get(pref.lower())
        if hit is not None:
            ordered.append(hit)
            used.add(hit.lower())
    rest = sorted(
        (m for m in models if m.lower() not in used),
        key=str.lower,
    )
    return ordered + rest


def _tokenn_quota_error(status: int, body: Any) -> bool:
    if status == 402:
        return True
    if not isinstance(body, dict):
        return False
    err = body.get("error")
    blob = ""
    if isinstance(err, dict):
        blob = f"{err.get('code') or ''} {err.get('type') or ''} {err.get('message') or ''}"
    elif isinstance(err, str):
        blob = err
    blob = blob.lower()
    return "quota" in blob or "insufficient" in blob or "balance" in blob


def _tokenn_rate_limited(status: int, body: Any) -> bool:
    if status == 429:
        return True
    if not isinstance(body, dict):
        return False
    err = body.get("error")
    blob = ""
    if isinstance(err, dict):
        blob = f"{err.get('code') or ''} {err.get('type') or ''} {err.get('message') or ''}"
    elif isinstance(err, str):
        blob = err
    blob = blob.lower()
    return "rate" in blob or "too many" in blob


async def _pick_tokenn_probe_key(
    client: Any, *, base: str, pool: list[str]
) -> str:
    """Prefer a key with the highest remain_quota for probing."""
    from app.services.openai_llm import fetch_remain_quota

    if not pool:
        return ""
    best = pool[0]
    best_q = -1
    for k in pool:
        q = await fetch_remain_quota(api_key=k, base_url=base, timeout=5.0)
        if q is None:
            continue
        if q > best_q:
            best_q = q
            best = k
    if best_q >= 0:
        logger.info(
            "Tokenn probe key %s remain_quota=%s",
            tokenn_key_fp(best),
            best_q,
        )
    return best


async def _probe_tokenn_model(
    client: Any,
    *,
    base: str,
    api_keys: list[str],
    model: str,
) -> bool:
    """True if chat/completions accepts the model (live, not just /models).

    402 / insufficient_quota is a *key* problem — try the next key, do not
    mark the model dead.
    """
    import asyncio

    if not api_keys:
        return False
    last_soft = False  # quota / rate-limit — not a model failure
    for api_key in api_keys:
        for attempt in range(2):
            try:
                r = await client.post(
                    f"{base}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": "1"}],
                        "max_tokens": 1,
                    },
                )
                try:
                    body = r.json()
                except Exception:
                    body = {}
                if _tokenn_quota_error(r.status_code, body):
                    last_soft = True
                    break  # next key
                if _tokenn_rate_limited(r.status_code, body):
                    last_soft = True
                    await asyncio.sleep(1.2 * (attempt + 1))
                    continue
                if r.status_code != 200:
                    logger.debug(
                        "Tokenn probe %s HTTP %s: %s",
                        model,
                        r.status_code,
                        (r.text or "")[:200],
                    )
                    return False
                if not isinstance(body, dict):
                    return False
                if body.get("error"):
                    logger.debug(
                        "Tokenn probe %s error body: %s", model, body.get("error")
                    )
                    return False
                if isinstance(body.get("choices"), list) and body["choices"]:
                    return True
                return bool(body.get("id") or body.get("model"))
            except Exception as exc:
                logger.debug("Tokenn probe %s failed: %s", model, exc)
                await asyncio.sleep(0.4)
                continue
    if last_soft:
        logger.warning(
            "Tokenn probe %s: soft fail (quota/rate) — keep in list",
            model,
        )
        return True
    return False


async def list_tokenn_models(*, force: bool = False) -> list[str]:
    """Models from GET /models that actually answer chat/completions (cached ~15m)."""
    import asyncio
    import time

    import httpx

    global _tokenn_models_cache
    now = time.monotonic()
    if (
        not force
        and _tokenn_models_cache is not None
        and now < _tokenn_models_cache[0]
    ):
        return list(_tokenn_models_cache[1])

    # Ensure DB key pool is warm (bot startup loads it; admin refresh may race)
    if not _tokenn_key_cache_loaded:
        try:
            await reload_tokenn_api_key_cache()
        except Exception:
            logger.debug("tokenn key cache warm failed", exc_info=True)

    settings = get_settings()
    pool = tokenn_key_pool(settings)
    base = (settings.tokenn_base_url or "https://api.tokenn.pro/v1").rstrip("/")
    if not pool or not base:
        return []

    try:
        async with httpx.AsyncClient(timeout=_TOKENN_PROBE_TIMEOUT) as client:
            probe_key = await _pick_tokenn_probe_key(
                client, base=base, pool=pool
            )
            # Try catalog fetch with probe key first, then any pool key
            catalog: list[str] = []
            for k in [probe_key, *pool]:
                if not k:
                    continue
                r = await client.get(
                    f"{base}/models",
                    headers={"Authorization": f"Bearer {k}"},
                )
                if r.status_code != 200:
                    continue
                try:
                    body = r.json()
                except Exception:
                    body = {}
                catalog = _parse_tokenn_model_ids(body)
                if catalog:
                    break
            if not catalog:
                logger.warning("Tokenn /models empty or failed for all keys")
                return list(_tokenn_models_cache[1]) if _tokenn_models_cache else []

            # Prefer allowlist ∩ catalog; if none match, probe whole catalog
            allow_l = {m.lower() for m in TOKENN_MODEL_ALLOWLIST}
            preferred = [m for m in catalog if m.lower() in allow_l]
            candidates = preferred or list(catalog)

            # Probe with richest key first, then the rest on quota miss
            key_order = [probe_key] + [k for k in pool if k != probe_key]
            key_order = [k for k in key_order if k]

            sem = asyncio.Semaphore(_TOKENN_PROBE_CONCURRENCY)
            ok_flags: list[bool] = [False] * len(candidates)

            async def _one(i: int, mid: str) -> None:
                async with sem:
                    await asyncio.sleep(_TOKENN_PROBE_GAP_SEC * (i % 3))
                    ok_flags[i] = await _probe_tokenn_model(
                        client, base=base, api_keys=key_order, model=mid
                    )

            await asyncio.gather(
                *(_one(i, mid) for i, mid in enumerate(candidates))
            )
            live = [mid for mid, ok in zip(candidates, ok_flags) if ok]
            dead = [mid for mid, ok in zip(candidates, ok_flags) if not ok]
            if dead:
                logger.info(
                    "Tokenn models probed: %s ok, %s unavailable: %s",
                    len(live),
                    len(dead),
                    ", ".join(dead[:20]),
                )
            ordered = _order_tokenn_models(live)
            _tokenn_models_cache = (now + _TOKENN_MODELS_TTL_SEC, ordered)
            return list(ordered)
    except Exception as exc:
        logger.warning("Tokenn /models+probe failed: %s", exc)
        return list(_tokenn_models_cache[1]) if _tokenn_models_cache else []


def _tools_allowlist(settings: Settings) -> set[str] | None:
    """None = try all; empty set = none; else only listed provider ids."""
    raw = (settings.coach_tools_providers or "").strip().lower()
    if not raw:
        return None
    if raw in {"0", "false", "no", "off", "disabled", "none"}:
        return set()
    return {p.strip() for p in raw.split(",") if p.strip()}


def provider_supports_tools(provider_id: str, settings: Settings | None = None) -> bool:
    """Env allowlist + runtime fail cache."""
    import time

    s = settings or get_settings()
    allow = _tools_allowlist(s)
    if allow is not None and provider_id not in allow:
        return False
    cached = _tools_support_cache.get(provider_id)
    if cached and time.monotonic() < cached[0]:
        return cached[1]
    return True


def mark_tools_unsupported(provider_id: str) -> None:
    import time

    _tools_support_cache[provider_id] = (
        time.monotonic() + _TOOLS_FAIL_TTL_SEC,
        False,
    )
    logger.info("Provider %s marked tools-unsupported for %ss", provider_id, int(_TOOLS_FAIL_TTL_SEC))


def mark_tools_supported(provider_id: str) -> None:
    import time

    _tools_support_cache[provider_id] = (time.monotonic() + 3600.0, True)


def _looks_like_tools_error(error: str | None) -> bool:
    if not error:
        return False
    low = error.lower()
    needles = (
        "tool",
        "function_call",
        "function call",
        "functiondeclaration",
        "function_declaration",
        "tool_choice",
        "unsupported",
        "not supported",
        "unknown field",
        "extra inputs",
    )
    return any(n in low for n in needles)


def _specs_from_settings(settings: Settings | None = None) -> dict[str, ProviderSpec]:
    s = settings or get_settings()
    return {
        PROVIDER_GEMINI: ProviderSpec(
            id=PROVIDER_GEMINI,
            label="Gemini",
            kind="gemini",
            api_key=(s.gemini_api_key or "").strip(),
            model=(s.gemini_model or "gemini-2.5-flash-lite").strip(),
            supports_tools=provider_supports_tools(PROVIDER_GEMINI, s),
        ),
        PROVIDER_TOKENN: ProviderSpec(
            id=PROVIDER_TOKENN,
            label="Tokenn",
            kind="openai",
            api_key=effective_tokenn_api_key(s),
            model=effective_tokenn_model(s),
            base_url=(s.tokenn_base_url or "https://api.tokenn.pro/v1").rstrip("/"),
            supports_tools=provider_supports_tools(PROVIDER_TOKENN, s),
        ),
        PROVIDER_DEEPSEEK: ProviderSpec(
            id=PROVIDER_DEEPSEEK,
            label="DeepSeek",
            kind="openai",
            api_key=(s.deepseek_api_key or "").strip(),
            model=(s.deepseek_model or "deepseek-chat").strip(),
            base_url=(s.deepseek_base_url or "https://api.deepseek.com").rstrip("/"),
            supports_tools=provider_supports_tools(PROVIDER_DEEPSEEK, s),
        ),
        PROVIDER_QWEN: ProviderSpec(
            id=PROVIDER_QWEN,
            label="Qwen",
            kind="openai",
            api_key=(s.qwen_api_key or "").strip(),
            model=(s.qwen_model or "qwen-flash").strip(),
            base_url=(
                s.qwen_base_url
                or "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
            ).rstrip("/"),
            supports_tools=provider_supports_tools(PROVIDER_QWEN, s),
        ),
    }


def list_provider_specs() -> list[ProviderSpec]:
    return list(_specs_from_settings().values())


def get_provider_spec(provider_id: str) -> ProviderSpec | None:
    return _specs_from_settings().get(provider_id)


def provider_configured(spec: ProviderSpec) -> bool:
    if spec.kind == "gemini":
        return bool(spec.api_key)
    return bool(spec.api_key and spec.base_url)


async def get_active_provider_id(session: AsyncSession | None = None) -> str:
    """DB override if set and known; else env COACH_PROVIDER; else first configured."""
    settings = get_settings()
    env_default = (settings.coach_provider or PROVIDER_GEMINI).strip().lower()

    async def _from_db(s: AsyncSession) -> str | None:
        row = await s.get(AppSetting, SETTING_PROVIDER)
        if row and row.value:
            return row.value.strip().lower()
        return None

    if session is not None:
        db_val = await _from_db(session)
    else:
        async with SessionLocal() as s:
            db_val = await _from_db(s)

    specs = _specs_from_settings()
    if db_val and db_val in specs:
        return db_val
    if env_default in specs:
        return env_default
    for pid in (PROVIDER_TOKENN, PROVIDER_GEMINI, PROVIDER_DEEPSEEK, PROVIDER_QWEN):
        if provider_configured(specs[pid]):
            return pid
    return env_default if env_default in specs else PROVIDER_GEMINI


async def set_active_provider(session: AsyncSession, provider_id: str) -> bool:
    pid = provider_id.strip().lower()
    if pid not in _specs_from_settings():
        return False
    row = await session.get(AppSetting, SETTING_PROVIDER)
    if row is None:
        session.add(AppSetting(key=SETTING_PROVIDER, value=pid))
    else:
        row.value = pid
    await session.commit()
    return True


def _parse_enabled_value(raw: str | None) -> bool:
    if raw is None or raw.strip() == "":
        return True
    text = raw.strip().lower()
    if text in {"0", "false", "no", "off", "disabled"}:
        return False
    if text in {"1", "true", "yes", "on", "enabled"}:
        return True
    return True


async def is_coach_enabled(session: AsyncSession | None = None) -> bool:
    """Env NN_ENABLED AND admin DB toggle (default on)."""
    settings = get_settings()
    if not settings.nn_enabled:
        return False

    async def _from_db(s: AsyncSession) -> bool:
        row = await s.get(AppSetting, SETTING_ENABLED)
        return _parse_enabled_value(row.value if row else None)

    if session is not None:
        return await _from_db(session)
    async with SessionLocal() as s:
        return await _from_db(s)


async def set_coach_enabled(session: AsyncSession, enabled: bool) -> None:
    value = "1" if enabled else "0"
    row = await session.get(AppSetting, SETTING_ENABLED)
    if row is None:
        session.add(AppSetting(key=SETTING_ENABLED, value=value))
    else:
        row.value = value
    await session.commit()


async def ping_provider(spec: ProviderSpec, *, timeout: float | None = None) -> bool:
    settings = get_settings()
    t = timeout if timeout is not None else settings.nn_health_timeout_sec
    if not provider_configured(spec):
        return False
    if spec.kind == "gemini":
        # ping_gemini uses settings key; temporarily ok since same key as spec
        return await ping_gemini()
    return await ping_openai_compatible(
        api_key=spec.api_key, base_url=spec.base_url, timeout=t
    )


async def generate_with_provider(
    *,
    provider_id: str | None = None,
    system: str,
    user_text: str,
    history: list[dict[str, str]] | None = None,
    max_tokens: int | None = None,
    model: str | None = None,
    image_bytes: bytes | None = None,
    image_mime: str = "image/jpeg",
    thinking: str | None = None,
) -> tuple[str, GeminiResult]:
    """Returns (provider_id_used, result). Never raises.

    Optional image_bytes enables multimodal (Gemini inline_data / OpenAI image_url).
    ``thinking`` overrides the saved Tokenn level for this call (chat coach
    passes the gateway floor). Other providers ignore it.
    """
    settings = get_settings()
    pid = provider_id or await get_active_provider_id()
    spec = get_provider_spec(pid)
    if spec is None or not provider_configured(spec):
        return pid, GeminiResult(status="error", error=f"provider {pid} not configured")

    tokens = int(max_tokens) if max_tokens else 1024
    timeout = completion_timeout_sec(
        tokens, settings.nn_timeout_sec, has_image=bool(image_bytes)
    )
    model_id = (model or "").strip() or spec.model
    tokenn_web: bool | None = None
    send_user = user_text
    if pid == PROVIDER_TOKENN:
        if not _tokenn_opts_loaded:
            await reload_tokenn_opts_cache()
        opts = get_tokenn_request_opts()
        if not (model or "").strip():
            model_id = str(opts["model"])
        tokenn_web = bool(opts["web"])
        level = opts["thinking"]
        if thinking is not None:
            level = normalize_tokenn_thinking(thinking)
        send_user = apply_tokenn_thinking_suffix(user_text, level)
    if spec.kind == "gemini":
        result = await generate_content(
            system=system,
            user_text=user_text,
            history=history,
            max_output_tokens=tokens,
            model=model_id,
            image_bytes=image_bytes,
            image_mime=image_mime,
        )
        return pid, result

    async def _once(api_key: str) -> GeminiResult:
        return await chat_completions(
            api_key=api_key,
            base_url=spec.base_url,
            model=model_id,
            system=system,
            user_text=send_user,
            history=history,
            timeout=timeout,
            max_tokens=tokens,
            image_bytes=image_bytes,
            image_mime=image_mime,
            web=tokenn_web,
        )

    if pid == PROVIDER_TOKENN:
        result = await _with_tokenn_key_failover(_once)
    else:
        result = await _once(spec.api_key)
    return pid, result


async def generate_with_provider_tools(
    *,
    provider_id: str | None = None,
    system: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    gemini_contents: list[dict[str, Any]] | None = None,
    gemini_declarations: list[dict[str, Any]] | None = None,
    max_tokens: int | None = None,
    model: str | None = None,
    thinking: str | None = None,
) -> tuple[str, Any]:
    """Native tool-calling round. Returns (provider_id, GeminiResult). Never raises.

    OpenAI path uses ``messages`` + OpenAI-shaped ``tools``.
    Gemini path uses ``gemini_contents`` + ``gemini_declarations``.
    On tools-related failure marks provider unsupported for TTL.
    ``thinking`` overrides the saved Tokenn level for this call.
    """
    from app.services.gemini_client import GeminiResult, generate_content_tools
    from app.services.openai_llm import chat_completions_tools

    settings = get_settings()
    pid = provider_id or await get_active_provider_id()
    spec = get_provider_spec(pid)
    if spec is None or not provider_configured(spec):
        return pid, GeminiResult(status="error", error=f"provider {pid} not configured")
    if not spec.supports_tools:
        return pid, GeminiResult(status="error", error="tools_unsupported")

    tokens = int(max_tokens) if max_tokens else 1024
    timeout = completion_timeout_sec(tokens, settings.nn_timeout_sec)
    model_id = (model or "").strip() or spec.model
    tokenn_web: bool | None = None
    send_messages = messages
    if pid == PROVIDER_TOKENN:
        if not _tokenn_opts_loaded:
            await reload_tokenn_opts_cache()
        opts = get_tokenn_request_opts()
        if not (model or "").strip():
            model_id = str(opts["model"])
        tokenn_web = bool(opts["web"])
        level = opts["thinking"]
        if thinking is not None:
            level = normalize_tokenn_thinking(thinking)
        send_messages = _apply_thinking_to_messages(messages, level)

    if spec.kind == "gemini":
        decls = gemini_declarations or []
        contents = gemini_contents or []
        result = await generate_content_tools(
            system=system,
            contents=contents,
            function_declarations=decls,
            max_output_tokens=tokens,
            model=model_id,
        )
    else:

        async def _once(api_key: str) -> GeminiResult:
            return await chat_completions_tools(
                api_key=api_key,
                base_url=spec.base_url,
                model=model_id,
                messages=send_messages,
                tools=tools,
                timeout=timeout,
                max_tokens=tokens,
                web=tokenn_web,
            )

        if pid == PROVIDER_TOKENN:
            result = await _with_tokenn_key_failover(_once)
        else:
            result = await _once(spec.api_key)

    if result.status != "ok" and _looks_like_tools_error(result.error):
        mark_tools_unsupported(pid)
    elif result.status == "ok":
        mark_tools_supported(pid)
    return pid, result


async def providers_status_snapshot() -> list[dict[str, Any]]:
    """Ping all presets for admin UI."""
    active = await get_active_provider_id()
    out: list[dict[str, Any]] = []
    for spec in list_provider_specs():
        configured = provider_configured(spec)
        online = False
        if configured:
            try:
                online = await ping_provider(spec)
            except Exception:
                online = False
        entry: dict[str, Any] = {
            "id": spec.id,
            "label": spec.label,
            "kind": spec.kind,
            "model": spec.model,
            "configured": configured,
            "online": online,
            "active": spec.id == active,
            "base_url": spec.base_url or None,
            "key_mask": mask_api_key(spec.api_key) if configured else None,
            "key_source": (
                tokenn_key_source() if spec.id == PROVIDER_TOKENN else "env"
            ),
            "supports_tools": spec.supports_tools,
        }
        if spec.id == PROVIDER_TOKENN:
            entry["key_pool"] = tokenn_keys_snapshot()
        out.append(entry)
    return out
