"""LLM access for the agents: Azure OpenAI, or any OpenAI-compatible endpoint
(Groq, OpenRouter, OpenAI, Ollama, LM Studio and similar).

The client is rebuilt from the database whenever settings change, so an
administrator can switch provider or rotate the key in the UI without restarting.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from openai import AzureOpenAI, OpenAI

from app.repositories.stores import Repositories

log = logging.getLogger(__name__)
LOG_TEXT_LIMIT = 20_000  # longest single text kept in llm_call_log, so one huge tool result cannot bloat the table

# The name is historical; it holds the key for whichever provider is selected.
SECRET_NAME = "azure_openai_api_key"
AZURE = "AZURE"
OPENAI_COMPATIBLE = "OPENAI_COMPATIBLE"


@dataclass
class ChatReply:
    message: Any
    tokens: int


@dataclass
class LlmCaller:
    """Who is asking. Every call is written to llm_call_log under this agent name."""

    agent: str
    document_id: str | None = None
    order_no: str | None = None
    run_id: int | None = None
    turn: int = 1
    source_type: str | None = None   # EMAIL, FOLDER or MANUAL: where the document or message came from
    source_label: str | None = None  # mail subject or file name, for the Token Usage search


def provider_of(config: dict) -> str:
    """Settings saved before the provider choice existed were always Azure."""
    return config.get("provider") or AZURE


def base_url(endpoint: str) -> str:
    """Accept the base URL with or without a pasted /chat/completions on the end."""
    url = endpoint.strip().rstrip("/")
    for suffix in ("/chat/completions", "/completions"):
        if url.endswith(suffix):
            url = url[: -len(suffix)].rstrip("/")
    return url


def build_client(config: dict, key: str) -> AzureOpenAI | OpenAI:
    if provider_of(config) == AZURE:
        return AzureOpenAI(azure_endpoint=config["endpoint"], api_key=key, api_version=config["api_version"], max_retries=3, timeout=120)
    return OpenAI(base_url=base_url(config["endpoint"]), api_key=key, max_retries=3, timeout=120)


class LlmGateway:
    def __init__(self, repos: Repositories):
        self._repos = repos
        self._client: AzureOpenAI | OpenAI | None = None
        self._fingerprint: tuple | None = None
        self._model_cache: tuple[tuple, str] | None = None  # (fingerprint + configured name, name the endpoint uses)

    @property
    def settings(self) -> dict:
        return self._repos.settings.get("ai_settings")

    def _resolve(self) -> AzureOpenAI | OpenAI | None:
        config = self.settings
        key = self._repos.secrets.get(SECRET_NAME)
        if not (config.get("enabled") and config.get("endpoint") and key):
            self._client, self._fingerprint = None, None
            return None
        fingerprint = (provider_of(config), config["endpoint"], config.get("api_version"), key)
        if fingerprint != self._fingerprint:
            self._client = build_client(config, key)
            self._fingerprint = fingerprint
        return self._client

    def available_models(self) -> list[str]:
        """Model ids the endpoint offers (OpenAI-compatible only; Azure uses deployment names)."""
        client = self._resolve()
        if client is None or provider_of(self.settings) == AZURE:
            return []
        return [m.id for m in client.models.list()]

    def model_name(self) -> str:
        """The configured model, spelled the way the endpoint lists it. Model ids are
        case-sensitive, so "gemma-4-31B-it" fails where "gemma-4-31b-it" works."""
        configured = self.settings["deployment"].strip()
        if provider_of(self.settings) == AZURE:
            return configured
        self._resolve()
        cache_key = (self._fingerprint, configured)
        if self._model_cache and self._model_cache[0] == cache_key:
            return self._model_cache[1]
        resolved = configured
        try:
            models = self.available_models()
            if configured not in models:
                resolved = next((m for m in models if m.lower() == configured.lower()), configured)
        except Exception:
            log.debug("Could not list models; using the configured name", exc_info=True)
        self._model_cache = (cache_key, resolved)
        return resolved

    @property
    def available(self) -> bool:
        return self._resolve() is not None

    @property
    def can_see_images(self) -> bool:
        """False for text-only models; map questions then stay with the colour scan."""
        return self.available and self.settings.get("supports_images", True)

    def _prepare(self, messages: list[dict]) -> list[dict]:
        images = self.settings.get("supports_images", True)
        keep_detail = provider_of(self.settings) == AZURE
        prepared = []
        for message in messages:
            content = message.get("content")
            if isinstance(content, list):
                parts = []
                for part in content:
                    if part.get("type") == "image_url":
                        if not images:
                            continue
                        if not keep_detail:  # not every provider accepts "detail"
                            part = {"type": "image_url", "image_url": {"url": part["image_url"]["url"]}}
                    parts.append(part)
                message = {**message, "content": parts}
            prepared.append(message)
        return prepared

    def chat(self, messages: list[dict], tools: list[dict] | None = None, json_mode: bool = False, caller: LlmCaller | None = None) -> ChatReply:
        """Send one request to the model. With a ``caller``, the request and the response
        (or the error) are recorded in llm_call_log under that agent's name."""
        client = self._resolve()
        if client is None:
            raise RuntimeError("The AI model is not configured or is switched off (Admin > AI Settings).")
        kwargs: dict[str, Any] = {"model": self.model_name(), "messages": self._prepare(messages), "temperature": 0}
        if tools:
            kwargs["tools"] = tools
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        started = time.monotonic()
        try:
            response = client.chat.completions.create(**kwargs)
        except Exception as exc:
            self._record(caller, kwargs, None, None, started, str(exc))
            raise
        self._record(caller, kwargs, response.choices[0].message, response.usage, started, None)
        return ChatReply(response.choices[0].message, response.usage.total_tokens if response.usage else 0)

    def ask_json(self, system: str, user: Any, caller: LlmCaller | None = None) -> tuple[dict, int]:
        reply = self.chat([{"role": "system", "content": system}, {"role": "user", "content": user}], json_mode=True, caller=caller)
        return json.loads(reply.message.content), reply.tokens

    # ------------------------------------------------------------------ call log
    def _record(self, caller: LlmCaller | None, request: dict, message: Any, usage: Any, started: float, error: str | None) -> None:
        """Write one row to llm_call_log. Logging must never stop the agent, so failures are only warned."""
        if caller is None:
            return
        try:
            tool_calls = [{"name": c.function.name, "arguments": c.function.arguments} for c in (message.tool_calls or [])] if message else []
            self._repos.llm_calls.add(
                agent=caller.agent, document_id=caller.document_id, order_no=caller.order_no, run_id=caller.run_id, turn=caller.turn,
                source_type=caller.source_type, source_label=(caller.source_label or "")[:300] or None,
                provider=provider_of(self.settings), model=request["model"],
                tools_offered=[t["function"]["name"] for t in request.get("tools", [])],
                request={"messages": [_loggable(m) for m in request["messages"]]},
                response={"content": _clip(message.content or ""), "tool_calls": tool_calls} if message else None,
                tool_calls=tool_calls,
                prompt_tokens=getattr(usage, "prompt_tokens", 0) or 0, completion_tokens=getattr(usage, "completion_tokens", 0) or 0,
                total_tokens=getattr(usage, "total_tokens", 0) or 0, duration_ms=int((time.monotonic() - started) * 1000),
                status="ERROR" if error else "OK", error=_clip(error) if error else None,
            )
        except Exception:
            log.warning("Could not write llm_call_log", exc_info=True)


def _clip(text: str) -> str:
    return text if len(text) <= LOG_TEXT_LIMIT else text[:LOG_TEXT_LIMIT] + f" …[{len(text) - LOG_TEXT_LIMIT} more characters]"


def _loggable(message: dict) -> dict:
    """A message as stored in the log: images replaced by a short note, long text clipped."""
    content = message.get("content")
    if isinstance(content, list):
        parts = []
        for part in content:
            if part.get("type") == "image_url":
                size_kb = len(part["image_url"]["url"]) * 3 // 4 // 1024
                parts.append({"type": "image", "note": f"image sent to the model ({size_kb} KB, not stored)"})
            else:
                parts.append({**part, "text": _clip(part.get("text", ""))})
        content = parts
    elif isinstance(content, str):
        content = _clip(content)
    return {**message, "content": content}


def assistant_turn(message: Any) -> dict:
    """The model's reply as a message to send back, without provider-only fields
    (such as Groq's "reasoning") that other providers reject."""
    turn: dict[str, Any] = {"role": "assistant", "content": message.content or ""}
    if message.tool_calls:
        turn["tool_calls"] = [{"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}} for c in message.tool_calls]
    return turn


def image_part(image_base64: str, detail: str = "high") -> dict:
    return {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_base64}", "detail": detail}}
