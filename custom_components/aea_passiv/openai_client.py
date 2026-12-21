"""Small bounded OpenAI Responses API client. Never logs credentials or prompts."""
from __future__ import annotations

import asyncio
import json
import logging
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

    def __init__(self, code: str, *, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.uncertain = uncertain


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
                    raise OpenAIRequestError(f"api_http_{response.status}", uncertain=False)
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
