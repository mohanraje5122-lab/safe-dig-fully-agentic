"""The agentic loop shared by every agent: the LLM chooses MCP tools, the loop runs them.

How one agent run works
-----------------------
1. The agent gives the loop its prompt (from ``app/prompts``), a task (the facts of this
   document or message) and the MCP tools it is allowed to use.
2. The loop sends prompt + task + tool list to the LLM.
3. The LLM answers with tool calls ("call extract_document_fields") or with its final JSON.
4. For each tool call the loop runs the real MCP tool and sends the result back.
5. Steps 2-4 repeat until the LLM gives its final JSON or the turn limit is reached.
6. The loop checks the JSON has the required keys and returns it, with every tool result,
   to the agent. The agent applies its safety checks and saves the outcome.

Every request and response is logged in ``llm_call_log`` (see ``LlmGateway.chat``) and every
tool call is counted and shown on the Live Monitor (see ``ToolBelt``).

Safety built in
---------------
* The model only sees the tools granted to this agent.
* Arguments such as file paths and document ids are *bound* by the agent: they are
  hidden from the model and filled in here, so the model can only act on its own document.
* If the model is unavailable or never returns valid JSON, :class:`AgentLlmError` is raised.
  The orchestrator then stops this document and retries it later (fully agentic: no rule fallback).
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.agents.base import AgentContext
from app.agents.llm import LlmCaller, assistant_turn, image_part

log = logging.getLogger(__name__)

# A bound argument value can be fixed, or computed when the tool is called.
# A callable receives (arguments the model sent, the loop so far) and returns the arguments to add.
Binding = dict[str, Any] | Callable[[dict, "LoopResult"], dict[str, Any]]


class AgentLlmError(RuntimeError):
    """The LLM could not complete the agent's task. The orchestrator stops the document and retries."""


class LlmRateLimited(AgentLlmError):
    """The LLM provider refused because of its rate limit (HTTP 429), e.g. Groq's tokens-per-day limit.
    Not the document's fault: the orchestrator pauses all agents for ``retry_after`` seconds and the
    document keeps its attempts."""

    def __init__(self, message: str, retry_after: float):
        super().__init__(message)
        self.retry_after = retry_after


DEFAULT_RATE_LIMIT_PAUSE = 60.0


def retry_after_seconds(text: str) -> float:
    """Groq says e.g. "Please try again in 4m23.52s"; other providers send seconds."""
    match = re.search(r"try again in (?:(\d+)h)?(?:(\d+)m)?([\d.]+)s", text)
    if not match:
        return DEFAULT_RATE_LIMIT_PAUSE
    hours, minutes, seconds = match.groups()
    return int(hours or 0) * 3600 + int(minutes or 0) * 60 + float(seconds) + 1


@dataclass
class ToolGrant:
    """One MCP tool an agent lets the model use."""

    name: str                      # tool name, unique across all MCP servers (e.g. "extract_document_fields")
    bind: Binding | None = None    # arguments filled in by the agent, hidden from the model


@dataclass
class ToolRecord:
    """One tool call made during the loop: what was asked and what came back."""

    name: str
    arguments: dict
    result: dict | None
    error: str | None = None


@dataclass
class LoopResult:
    answer: dict = field(default_factory=dict)       # the model's final JSON
    records: list[ToolRecord] = field(default_factory=list)
    turns: int = 0

    def last(self, tool: str) -> dict | None:
        """The latest successful result of one tool, or None if the model never called it."""
        return next((r.result for r in reversed(self.records) if r.name == tool and r.result is not None), None)

    def tools_used(self) -> list[str]:
        return [r.name for r in self.records]


class AgentLoop:
    """Runs one agent task as a conversation between the LLM and the MCP tools."""

    def __init__(self, context: AgentContext, agent: str, prompt_text: str, *, document_id=None, order_no=None, extra_turns: int = 0,
                 source_type: str | None = None, source_label: str | None = None):
        self.context = context
        self.agent = agent
        self.prompt_text = prompt_text
        self.document_id = str(document_id) if document_id else None
        self.order_no = order_no
        self.source_type, self.source_label = source_type, source_label  # shown and filtered on the Token Usage screen
        settings = context.llm.settings
        # Agents with more tools (the PDF Analyst) may ask for extra turns on top of the setting.
        self.max_turns = int(settings.get("max_agent_turns", 8)) + extra_turns
        self.result_chars = int(settings.get("tool_result_chars", 6000))
        self.result = LoopResult()

    # ------------------------------------------------------------------ public
    def run(self, task: dict, grants: list[ToolGrant], required_keys: list[str], required_tools: list[str] | None = None) -> LoopResult:
        """Run the loop. ``required_tools`` must be called before the model may answer."""
        if not self.context.llm.available:
            raise AgentLlmError("The AI model is not configured or is switched off (Admin > AI Settings).")
        grants = [g for g in grants if self._allowed(g.name)]
        by_name = {g.name: g for g in grants}
        finish = self._submit_schema(required_keys)
        schemas = [self._schema(g) for g in grants] + [finish]
        how_to_finish = (
            "\n\n## In this run\n"
            f"- Tools you can call now: {', '.join([g.name for g in grants] + [SUBMIT])}. No other tool exists.\n"
            f"- When you have your final answer, call {SUBMIT} with the fields: {', '.join(required_keys)}.\n"
            f"- Do not write the answer as text and do not call a tool named json."
        )
        messages: list[dict] = [
            {"role": "system", "content": self.prompt_text + how_to_finish},
            {"role": "user", "content": "Task:\n" + json.dumps(task, default=str, indent=1)},
        ]
        result = self.result = LoopResult()  # kept on the loop, so the agent can clean up even after an error
        self._required, self._keys, self._nudged = [t for t in (required_tools or []) if t in by_name], required_keys, False

        for turn in range(1, self.max_turns + 1):
            result.turns = turn
            last_turn = turn == self.max_turns
            self.context.tools.note(f"{self.agent}: asking the AI model what to do next")
            # On the last turn only the finishing tool is offered, which forces the model to answer.
            reply = self._ask(messages, [finish] if last_turn else schemas, turn)
            message = reply.message
            rejected = getattr(reply, "rejected_tool", None)
            if rejected and rejected not in ("json", SUBMIT):  # the model asked for a tool it was not given
                messages.append({"role": "user", "content": f"The tool {rejected} is not available to you. Use only: {', '.join(by_name)} or {SUBMIT}."})
                continue

            if message.tool_calls:
                messages.append(assistant_turn(message))
                images: list[dict] = []
                for call in message.tool_calls:
                    if call.function.name == SUBMIT:  # the model's final answer
                        answer, feedback = self._accept(call.function.arguments, result, last_turn)
                        messages.append({"role": "tool", "tool_call_id": call.id, "content": feedback})
                        if answer is not None:
                            result.answer = answer
                            return result
                        continue
                    content, image = self._run_tool(call.function.name, call.function.arguments, by_name, result)
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": content})
                    if image:
                        images.append(image_part(image))
                if images:  # tool messages cannot carry images, so they follow as a user turn
                    messages.append({"role": "user", "content": [{"type": "text", "text": "Requested page image(s):"}, *images]})
                continue

            # Some models answer in plain text instead of calling the finishing tool: accept JSON there too.
            answer, feedback = self._accept(message.content or "", result, last_turn)
            if answer is not None:
                result.answer = answer
                return result
            messages.append(assistant_turn(message))
            messages.append({"role": "user", "content": feedback})
        raise AgentLlmError(f"{self.agent}: the AI model did not finish within {self.max_turns} turns.")

    def _accept(self, raw: str, result: "LoopResult", last_turn: bool) -> tuple[dict | None, str]:
        """Check a final answer. Returns (answer, "") or (None, what the model must fix)."""
        missing = [t for t in self._required if t not in result.tools_used()]
        if missing:
            if self._nudged or last_turn:  # the agent's safety checks rely on these results
                raise AgentLlmError(f"{self.agent}: the AI model answered without calling the required tool(s) {missing}.")
            self._nudged = True
            return None, f"Not accepted yet. Before answering you must call: {', '.join(missing)}."
        answer = self._parse(raw, self._keys)
        if answer is None:
            if last_turn:
                raise AgentLlmError(f"{self.agent}: the AI model did not return a valid answer with {self._keys}.")
            return None, f"Not accepted: call {SUBMIT} with all of these fields: {', '.join(self._keys)}."
        return answer, "Answer received."

    # ----------------------------------------------------------------- helpers
    def _allowed(self, tool: str) -> bool:
        """Image tools are offered only to models that can see images."""
        return self.context.llm.can_see_images or tool not in IMAGE_TOOLS

    def _ask(self, messages: list[dict], schemas: list[dict] | None, turn: int):
        caller = LlmCaller(self.agent, self.document_id, self.order_no, self.context.run_id, turn, self.source_type, self.source_label)
        try:
            reply = self.context.llm.chat(messages, tools=schemas or None, caller=caller)
        except Exception as exc:
            if getattr(exc, "status_code", None) == 429:
                wait = retry_after_seconds(str(exc))
                raise LlmRateLimited(f"{self.agent}: AI rate limit reached, paused for {wait:.0f} s: {exc}", wait) from exc
            recovered = _recover_rejected_answer(exc)
            if recovered is None:
                raise AgentLlmError(f"{self.agent}: the AI model request failed: {exc}") from exc
            return recovered  # the provider refused the call's format, but the model's answer was in it
        self.context.tokens_used += reply.tokens
        return reply

    @staticmethod
    def _submit_schema(required_keys: list[str]) -> dict:
        """The finishing tool: its arguments are the agent's required answer fields."""
        return {"type": "function", "function": {
            "name": SUBMIT, "description": "Give your final answer and finish the task. Call it once, when you are done.",
            "parameters": {"type": "object", "properties": {k: {"description": k} for k in required_keys}, "required": required_keys}}}

    def _schema(self, grant: ToolGrant) -> dict:
        """The OpenAI function schema of an MCP tool, without the arguments the agent binds."""
        server, spec = self.context.tools.hub.find_tool(grant.name)
        hidden = self._hidden_arguments(grant, spec.input_schema)
        properties = {k: v for k, v in spec.input_schema.get("properties", {}).items() if k not in hidden}
        required = [r for r in spec.input_schema.get("required", []) if r not in hidden]
        return {"type": "function", "function": {"name": grant.name, "description": spec.description,
                                                 "parameters": {"type": "object", "properties": properties, "required": required}}}

    @staticmethod
    def _hidden_arguments(grant: ToolGrant, input_schema: dict) -> set[str]:
        if grant.bind is None:
            return set()
        if isinstance(grant.bind, dict):
            return set(grant.bind)
        # A computed binding hides whatever the tool needs but the model should not choose.
        return set(getattr(grant.bind, "hides", ()))

    def _run_tool(self, name: str, raw_arguments: str, grants: dict[str, ToolGrant], result: LoopResult) -> tuple[str, str | None]:
        """Run one tool the model asked for. Returns (text for the model, image or None)."""
        grant = grants.get(name)
        if grant is None:
            return f"Tool {name} is not available to this agent.", None
        try:
            arguments = json.loads(raw_arguments or "{}") or {}
            bound = grant.bind(arguments, result) if callable(grant.bind) else dict(grant.bind or {})
            arguments = {k: v for k, v in arguments.items() if k not in bound} | bound
            server, _ = self.context.tools.hub.find_tool(name)
            output = self.context.tools.call(server, name, **arguments)
        except Exception as exc:  # the model can recover from a bad call, so tell it what went wrong
            result.records.append(ToolRecord(name, {}, None, str(exc)))
            return f"Tool failed: {exc}", None
        result.records.append(ToolRecord(name, {k: v for k, v in arguments.items() if k != "image_base64"}, output))
        return self._for_model(output)

    def _for_model(self, output: dict) -> tuple[str, str | None]:
        """What the model sees of a tool result: its model_view when the tool gives one, clipped."""
        image = output.get("image_base64")
        view = output.get("model_view", {k: v for k, v in output.items() if k != "image_base64"})
        text = json.dumps(view, default=str)
        if len(text) > self.result_chars:
            text = text[: self.result_chars] + f" …[clipped, {len(text) - self.result_chars} more characters]"
        if image:
            text = (text + " The image follows.") if self.context.llm.can_see_images else text
        return text, image if self.context.llm.can_see_images else None

    @staticmethod
    def _parse(content: str, required_keys: list[str]) -> dict | None:
        """The first JSON object in the model's reply, if it has every required key."""
        start, end = content.find("{"), content.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            answer = json.loads(content[start: end + 1])
        except ValueError:
            return None
        return answer if isinstance(answer, dict) and all(k in answer for k in required_keys) else None


# Tools that return a picture. Offered only when "Model can read images" is on in AI Settings.
IMAGE_TOOLS = {"view_page", "zoom_map_region"}
# The finishing tool every agent's model calls with its final answer (not an MCP tool).
SUBMIT = "submit_answer"


def _recover_rejected_answer(exc: Exception):
    """Groq rejects a call to a tool it was not given (for example a model inventing a "json"
    tool for its answer) with error tool_use_failed, but returns what the model generated.
    That text often is the final answer, so it is given back to the loop to check."""
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else None
    if not isinstance(error, dict) or error.get("code") != "tool_use_failed" or not error.get("failed_generation"):
        return None
    try:
        generated = json.loads(error["failed_generation"])
    except ValueError:
        return None
    answer = generated.get("arguments", generated) if isinstance(generated, dict) else None
    if not isinstance(answer, dict):
        return None
    from types import SimpleNamespace
    return SimpleNamespace(message=SimpleNamespace(content=json.dumps(answer), tool_calls=[]), tokens=0, rejected_tool=generated.get("name"))


def computed(hides: tuple[str, ...]):
    """Mark a binding function with the argument names it fills in, so they are hidden from the model."""

    def mark(function):
        function.hides = hides
        return function

    return mark
