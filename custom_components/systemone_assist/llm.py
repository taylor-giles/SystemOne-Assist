"""OpenAI-compatible chat client (llama.cpp server) over a failover ServerPool.

The LLM never chooses actions. It is used for two things only:
  * `extract`: fill in a value the decision model already decided is needed (a brightness, a color, a song),
    constrained by a JSON schema;
  * `reply`: write the spoken answer from the request and the facts of what happened.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any

from .servers import ServerPool

_LOGGER = logging.getLogger(__name__)


class LLMClient:
    def __init__(self, pool: ServerPool, model: str | None = None) -> None:
        self.pool = pool
        self.model = model or "default"

    async def _complete(self, messages: list[dict], max_tokens: int, temperature: float,
                        response_format: dict | None = None) -> str:
        body: dict[str, Any] = {"model": self.model, "messages": messages, "max_tokens": max_tokens,
                                "temperature": temperature, "stream": False}
        if response_format:
            body["response_format"] = response_format
        _url, data = await self.pool.post("/v1/chat/completions", body)
        return (data["choices"][0]["message"].get("content") or "").strip()

    async def reply(self, messages: list[dict]) -> str:
        return await self._complete(messages, max_tokens=150, temperature=0.4)

    async def extract(self, instruction: str, request: str, schema: dict) -> dict:
        """A JSON object matching `schema` (grammar-constrained on llama.cpp)."""
        messages = [
            {"role": "system", "content": "You extract one value for a smart home command. Answer with JSON "
                                          "only, matching the schema. " + instruction},
            {"role": "user", "content": request},
        ]
        text = await self._complete(messages, max_tokens=80, temperature=0.0,
                                    response_format={"type": "json_schema",
                                                     "json_schema": {"name": "value", "schema": schema}})
        text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
        try:
            value = json.loads(text)
        except ValueError:
            _LOGGER.warning("LLM returned non-JSON for a value: %r", text)
            return {}
        return value if isinstance(value, dict) else {}


class RecordingLLM:
    """The same interface as LLMClient, for one request: every call is appended to `events`
    (prompt, output or error, time), so the request's record shows what the LLM was asked."""

    def __init__(self, llm: LLMClient, events: list[dict]) -> None:
        self.llm, self.events = llm, events

    async def _record(self, event: dict, call):
        self.events.append(event)
        start = time.monotonic()
        try:
            event["output"] = await call
            return event["output"]
        except Exception as err:
            event["error"] = f"{type(err).__name__}: {err}"
            raise
        finally:
            event["ms"] = round((time.monotonic() - start) * 1000)

    async def reply(self, messages: list[dict]) -> str:
        return await self._record({"kind": "llm_reply", "prompt": messages[-1]["content"],
                                   "system": messages[0]["content"] if messages[0]["role"] == "system" else None,
                                   "history": len(messages) - 2},
                                  self.llm.reply(messages))

    async def extract(self, instruction: str, request: str, schema: dict) -> dict:
        return await self._record({"kind": "llm_value", "instruction": instruction, "request": request,
                                   "schema": schema},
                                  self.llm.extract(instruction, request, schema))
