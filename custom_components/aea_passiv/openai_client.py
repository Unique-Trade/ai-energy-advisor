"""Small bounded OpenAI Responses API client. Never logs credentials or prompts."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any
import uuid

from .advisor import (
    INSTRUCTIONS, MAX_OUTPUT_TOKENS, schema_for_input, response_json_text,
    safe_response_error,
)

LOG = logging.getLogger(__name__)
API_URL = "https://api.openai.com/v1/responses"


class OpenAIRequestError(Exception):
    """A redacted API/transport failure safe to expose as a short status."""

    def __init__(self, code: str, *, uncertain: bool = False, diagnostic: dict | None = None):
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain
        self.diagnostic = diagnostic


_SAFE_API_TOKEN = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
_SAFE_API_FIELD = re.compile(r"^[A-Za-z0-9_.$\[\]-]{1,120}$")
_UNSUPPORTED_SCHEMA_KEYWORD = re.compile(
    r"['\"]([A-Za-z][A-Za-z0-9_]*)['\"]\s+(?:is not permitted|is unsupported|is not supported)"
)


def _safe_error_diagnostic(payload: Any) -> dict:
    """Extract only fixed, allowlisted metadata from a rejected API response.

    The response message itself is deliberately never persisted: it can contain
    snippets of the submitted schema or other request details.
    """
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return {"code": "api_http_400", "field": "$request", "reason": "details_unavailable"}
    code = error.get("code")
    param = error.get("param")
    message = error.get("message")
    safe_code = code if isinstance(code, str) and _SAFE_API_TOKEN.fullmatch(code) else "api_http_400"
    field = param if isinstance(param, str) and _SAFE_API_FIELD.fullmatch(param) else "$request"
    reason = "api_request_rejected"
    if isinstance(message, str):
        match = _UNSUPPORTED_SCHEMA_KEYWORD.search(message)
        if match:
            reason = "unsupported_schema_keyword:" + match.group(1)
    return {"code": safe_code, "field": field, "reason": reason}


async def request_analysis(session: Any, api_key: str, model: str, analysis_input: dict,
                           *, max_output_tokens: int = MAX_OUTPUT_TOKENS,
                           max_attempts: int = 2, instructions: str = INSTRUCTIONS) -> dict:
    if not api_key or not isinstance(api_key, str):
        raise OpenAIRequestError("api_key_missing")
    if not isinstance(model, str) or not model:
        raise OpenAIRequestError("model_missing")
    user_input = json.dumps(analysis_input, ensure_ascii=False, separators=(",", ":"))
    body = {
        "model": model,
        "instructions": instructions,
        "input": user_input,
        "store": False,
        "max_output_tokens": max_output_tokens,
        "reasoning": {"effort": "low"},
        "text": {"format": {
            "type": "json_schema",
            "name": "aea_energy_advice",
            "strict": True,
            "schema": schema_for_input(analysis_input),
        }},
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
               "Idempotency-Key": str(uuid.uuid4())}
    timeout = getattr(session, "aea_timeout", None)
    if timeout is None:
        try:
            import aiohttp
            timeout = aiohttp.ClientTimeout(total=40, connect=8, sock_read=30)
        except ImportError as err:  # pragma: no cover - HA bundles aiohttp
            raise OpenAIRequestError("http_client_unavailable") from err

    last_error = None
    if max_attempts not in (1, 2):
        raise OpenAIRequestError("invalid_attempt_limit")
    for attempt in range(max_attempts):
        try:
            async with session.post(API_URL, headers=headers, json=body, timeout=timeout) as response:
                if response.status >= 500:
                    if attempt + 1 < max_attempts:
                        await asyncio.sleep(1)
                        continue
                    raise OpenAIRequestError("api_server_error", uncertain=True)
                if response.status == 429:
                    raise OpenAIRequestError("rate_limited", uncertain=False)
                if response.status in (401, 403):
                    raise OpenAIRequestError("api_authentication_failed", uncertain=False)
                if response.status >= 400:
                    diagnostic = None
                    if response.status == 400:
                        try:
                            diagnostic = _safe_error_diagnostic(
                                await response.json(content_type=None))
                        except Exception:
                            diagnostic = {"code": "api_http_400", "field": "$request",
                                          "reason": "details_unavailable"}
                    raise OpenAIRequestError(f"api_http_{response.status}", uncertain=False,
                                             diagnostic=diagnostic)
                payload = await response.json(content_type=None)
                usage = payload.get("usage", {})
                if not isinstance(usage, dict):
                    raise OpenAIRequestError("usage_missing", uncertain=True)
                try:
                    text = response_json_text(payload)
                    parsed = json.loads(text)
                except (ValueError, json.JSONDecodeError) as err:
                    return {"result": None, "usage": usage, "response_error": safe_response_error(err),
                            "response_id": payload.get("id"), "model": payload.get("model", model)}
                return {"result": parsed, "usage": usage, "response_error": None,
                        "response_id": payload.get("id"),
                        "model": payload.get("model", model)}
        except OpenAIRequestError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as err:
            last_error = err
            if attempt + 1 < max_attempts:
                await asyncio.sleep(1)
                continue
            # A timeout may happen after the API accepted the request. The caller
            # retains its conservative budget reservation in that case.
            raise OpenAIRequestError("api_transport_error", uncertain=True) from err
    if last_error is not None:
        raise OpenAIRequestError("api_server_error", uncertain=True) from last_error
    raise OpenAIRequestError("api_server_error", uncertain=True)
