"""One direct OpenAI Responses API request returning ordinary text."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from .advisor import INSTRUCTIONS, MAX_OUTPUT_TOKENS, MODEL_ID

API_URL = "https://api.openai.com/v1/responses"


class OpenAIRequestError(Exception):
    """A short, redacted failure code safe to persist in Home Assistant."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _response_text(payload: dict) -> str:
    if payload.get("status") != "completed":
        raise OpenAIRequestError("response_incomplete")
    chunks = []
    for item in payload.get("output", []):
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for content in item.get("content", []):
            if not isinstance(content, dict):
                continue
            if content.get("type") == "refusal":
                raise OpenAIRequestError("response_refusal")
            text = content.get("text")
            if content.get("type") == "output_text" and isinstance(text, str):
                chunks.append(text)
    result = "".join(chunks).strip()
    if not result:
        raise OpenAIRequestError("response_no_text")
    return result


async def request_analysis(session: Any, api_key: str, model: str, analysis_input: dict,
                           *, instructions: str | None = None,
                           max_output_tokens: int | None = None) -> dict:
    """Send one request. There is deliberately no retry or schema negotiation."""
    if not isinstance(api_key, str) or not api_key:
        raise OpenAIRequestError("api_key_missing")
    if model != MODEL_ID:
        raise OpenAIRequestError("model_not_supported")

    body = {
        "model": model,
        "instructions": instructions or INSTRUCTIONS,
        "input": json.dumps(analysis_input, ensure_ascii=False, separators=(",", ":")),
        "store": False,
        "max_output_tokens": max_output_tokens or MAX_OUTPUT_TOKENS,
        "reasoning": {"effort": "low"},
    }
    timeout = getattr(session, "aea_timeout", None)
    if timeout is None:
        try:
            import aiohttp
        except ImportError as err:  # pragma: no cover - Home Assistant bundles aiohttp
            raise OpenAIRequestError("http_client_unavailable") from err
        timeout = aiohttp.ClientTimeout(total=40, connect=8, sock_read=30)
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        async with session.post(API_URL, headers=headers, json=body, timeout=timeout) as response:
            if response.status == 401 or response.status == 403:
                raise OpenAIRequestError("api_authentication_failed")
            if response.status == 429:
                raise OpenAIRequestError("rate_limited")
            if response.status >= 500:
                raise OpenAIRequestError("api_server_error")
            if response.status >= 400:
                raise OpenAIRequestError(f"api_http_{response.status}")
            try:
                payload = await response.json(content_type=None)
            except Exception as err:
                raise OpenAIRequestError("response_not_json") from err
    except OpenAIRequestError:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as err:
        # Do not keep arbitrary transport exception text: it can contain request data.
        raise OpenAIRequestError("api_transport_error") from err

    if not isinstance(payload, dict):
        raise OpenAIRequestError("response_not_object")
    text = _response_text(payload)
    usage = payload.get("usage")
    return {
        "text": text,
        "usage": usage if isinstance(usage, dict) else {},
        "response_id": payload.get("id") if isinstance(payload.get("id"), str) else None,
        "model": payload.get("model") if isinstance(payload.get("model"), str) else model,
    }
