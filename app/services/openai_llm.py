"""OpenAI-compatible chat completions (DeepSeek, Qwen DashScope, etc.)."""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

from app.services.gemini_client import GeminiResult, ToolCall

logger = logging.getLogger("gymflex.openai_llm")


async def fetch_remain_quota(
    *,
    api_key: str,
    base_url: str,
    timeout: float = 5.0,
) -> int | None:
    """Tokenn/NewAPI-style GET /balance → remain_quota. None if unavailable."""
    key = (api_key or "").strip()
    base = (base_url or "").rstrip("/")
    if not key or not base:
        return None
    headers = {"Authorization": f"Bearer {key}"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.get(f"{base}/balance", headers=headers)
            if r.status_code != 200:
                return None
            body = r.json() if r.content else {}
            raw = body.get("remain_quota")
            if raw is None:
                return None
            return int(raw)
    except Exception as exc:
        logger.debug("remain_quota fetch failed: %s", exc)
        return None


async def ping_openai_compatible(
    *,
    api_key: str,
    base_url: str,
    timeout: float = 5.0,
) -> bool:
    key = (api_key or "").strip()
    base = (base_url or "").rstrip("/")
    if not key or not base:
        return False
    headers = {"Authorization": f"Bearer {key}"}
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            # Prefer /models; Tokenn and some gateways expose /balance instead
            for path in ("/models", "/balance"):
                r = await client.get(f"{base}{path}", headers=headers)
                if r.status_code == 200:
                    return True
                if r.status_code in {401, 403}:
                    return False
            return False
    except Exception as exc:
        logger.debug("OpenAI-compatible ping failed: %s", exc)
        return False


async def chat_completions(
    *,
    api_key: str,
    base_url: str,
    model: str,
    system: str,
    user_text: str,
    history: list[dict[str, str]] | None = None,
    timeout: float = 60.0,
    max_tokens: int = 1024,
    image_bytes: bytes | None = None,
    image_mime: str = "image/jpeg",
    web: bool | None = None,
) -> GeminiResult:
    """Never raises. Optional image_bytes → multimodal user content (image_url data URI)."""
    import base64

    key = (api_key or "").strip()
    base = (base_url or "").rstrip("/")
    if not key or not base:
        return GeminiResult(status="error", error="OpenAI-compatible key/url empty")

    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for turn in history or []:
        role = turn.get("role") or "user"
        if role not in {"user", "assistant", "system"}:
            role = "user"
        content = (turn.get("content") or "").strip()
        if content:
            messages.append({"role": role, "content": content})

    if image_bytes:
        mime = (image_mime or "image/jpeg").strip() or "image/jpeg"
        b64 = base64.b64encode(image_bytes).decode("ascii")
        messages.append(
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": user_text},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    },
                ],
            }
        )
    else:
        messages.append({"role": "user", "content": user_text})

    url = f"{base}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.4,
        "max_tokens": max(256, int(max_tokens)),
    }
    if web is not None:
        payload["web"] = bool(web)
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            try:
                body = r.json()
            except Exception:
                body = {}

            if r.status_code == 429:
                err = body.get("error") or {}
                msg = str(err.get("message") or body.get("message") or r.text)[:500]
                return GeminiResult(
                    status="429",
                    error=msg,
                    quota_id="openai_rpm_or_rpd",
                    duration_sec=time.monotonic() - started,
                )
            if r.status_code != 200:
                err = body.get("error") or {}
                msg = str(err.get("message") or body.get("message") or r.text)[:500]
                logger.warning("OpenAI LLM HTTP %s: %s", r.status_code, msg[:200])
                return GeminiResult(
                    status="error",
                    error=msg,
                    duration_sec=time.monotonic() - started,
                )

            choices = body.get("choices") or []
            text = ""
            finish_reason: str | None = None
            if choices:
                choice0 = choices[0] or {}
                msg = choice0.get("message") or {}
                # Keep edge whitespace so a length-cut continuation can join
                # mid-word (гипер + трофия) instead of always inserting a space.
                text = str(msg.get("content") or "")
                fr = choice0.get("finish_reason") or choice0.get("finishReason")
                if fr:
                    finish_reason = str(fr)
            usage = body.get("usage") or {}
            prompt_tok = int(usage.get("prompt_tokens") or 0)
            out_tok = int(usage.get("completion_tokens") or 0)
            if not text.strip():
                logger.warning(
                    "OpenAI LLM empty choices: finish_reason=%s "
                    "prompt_tokens=%s output_tokens=%s",
                    finish_reason,
                    prompt_tok,
                    out_tok,
                )
                return GeminiResult(
                    status="error",
                    error="empty choices",
                    prompt_tokens=prompt_tok,
                    output_tokens=out_tok,
                    finish_reason=finish_reason,
                    duration_sec=time.monotonic() - started,
                )
            return GeminiResult(
                text=text,
                status="ok",
                prompt_tokens=prompt_tok,
                output_tokens=out_tok,
                finish_reason=finish_reason,
                duration_sec=time.monotonic() - started,
            )
    except Exception as exc:
        logger.warning("OpenAI LLM failed: %s", exc)
        return GeminiResult(
            status="error",
            error=str(exc)[:500],
            duration_sec=time.monotonic() - started,
        )


def _parse_openai_tool_calls(raw: Any) -> list[ToolCall]:
    out: list[ToolCall] = []
    if not isinstance(raw, list):
        return out
    for item in raw:
        if not isinstance(item, dict):
            continue
        fn = item.get("function") or {}
        name = str(fn.get("name") or item.get("name") or "").strip()
        if not name:
            continue
        args_raw = fn.get("arguments") if "arguments" in fn else item.get("arguments")
        args: dict[str, Any] = {}
        if isinstance(args_raw, dict):
            args = dict(args_raw)
        elif isinstance(args_raw, str) and args_raw.strip():
            import json

            try:
                parsed = json.loads(args_raw)
                if isinstance(parsed, dict):
                    args = parsed
            except Exception:
                args = {}
        tid = str(item.get("id") or f"call_{name}_{len(out)}")
        out.append(ToolCall(id=tid, name=name, args=args))
    return out


async def chat_completions_tools(
    *,
    api_key: str,
    base_url: str,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    timeout: float = 60.0,
    max_tokens: int = 1024,
    web: bool | None = None,
) -> GeminiResult:
    """OpenAI-compatible chat with tools. Accepts full messages (incl. tool roles)."""
    key = (api_key or "").strip()
    base = (base_url or "").rstrip("/")
    if not key or not base:
        return GeminiResult(status="error", error="OpenAI-compatible key/url empty")

    url = f"{base}/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.4,
        "max_tokens": max(256, int(max_tokens)),
        "tools": tools,
        "tool_choice": "auto",
    }
    if web is not None:
        payload["web"] = bool(web)
    started = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {key}",
                    "Content-Type": "application/json",
                },
                json=payload,
            )
            try:
                body = r.json()
            except Exception:
                body = {}

            if r.status_code == 429:
                err = body.get("error") or {}
                msg = str(err.get("message") or body.get("message") or r.text)[:500]
                return GeminiResult(
                    status="429",
                    error=msg,
                    quota_id="openai_rpm_or_rpd",
                    duration_sec=time.monotonic() - started,
                )
            if r.status_code != 200:
                err = body.get("error") or {}
                msg = str(err.get("message") or body.get("message") or r.text)[:500]
                logger.warning("OpenAI tools HTTP %s: %s", r.status_code, msg[:200])
                return GeminiResult(
                    status="error",
                    error=msg,
                    duration_sec=time.monotonic() - started,
                )

            choices = body.get("choices") or []
            text = ""
            finish_reason: str | None = None
            tool_calls: list[ToolCall] = []
            if choices:
                choice0 = choices[0] or {}
                msg = choice0.get("message") or {}
                text = str(msg.get("content") or "")
                tool_calls = _parse_openai_tool_calls(msg.get("tool_calls"))
                fr = choice0.get("finish_reason") or choice0.get("finishReason")
                if fr:
                    finish_reason = str(fr)
            usage = body.get("usage") or {}
            prompt_tok = int(usage.get("prompt_tokens") or 0)
            out_tok = int(usage.get("completion_tokens") or 0)
            if not text.strip() and not tool_calls:
                logger.warning(
                    "OpenAI tools empty choices: finish_reason=%s "
                    "prompt_tokens=%s output_tokens=%s",
                    finish_reason,
                    prompt_tok,
                    out_tok,
                )
                return GeminiResult(
                    status="error",
                    error="empty choices",
                    prompt_tokens=prompt_tok,
                    output_tokens=out_tok,
                    finish_reason=finish_reason,
                    duration_sec=time.monotonic() - started,
                )
            return GeminiResult(
                text=text if text.strip() else None,
                status="ok",
                prompt_tokens=prompt_tok,
                output_tokens=out_tok,
                finish_reason=finish_reason,
                duration_sec=time.monotonic() - started,
                tool_calls=tool_calls or None,
            )
    except Exception as exc:
        logger.warning("OpenAI tools LLM failed: %s", exc)
        return GeminiResult(
            status="error",
            error=str(exc)[:500],
            duration_sec=time.monotonic() - started,
        )
