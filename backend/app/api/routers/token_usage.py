"""Token Usage screen (under Live Monitor): every LLM request and response, per agent.

Reads the table llm_call_log (written by LlmGateway.chat for every agent). Administrators and
super users only (permission monitor.token_usage), because requests contain email text.
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import CurrentUser, get_repos, page_of, require
from app.repositories.stores import Repositories

router = APIRouter(prefix="/api/token-usage", tags=["token-usage"])
PERMISSION = "monitor.token_usage"
EXCERPT_CHARS = 220

# The tabs, in pipeline order. Names are exactly as the agents log them.
AGENTS = ["Intake Agent", "Document Classifier", "PDF Analyst", "Validator", "User Confirmation Agent", "Publisher"]
Source = Literal["EMAIL", "FOLDER", "MANUAL"]


def _filters(agent: str | None, date_from: date | None, date_to: date | None, source: str | None, search: str | None) -> dict:
    if agent and agent not in AGENTS:
        raise HTTPException(400, "Unknown agent.")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(400, "The start date is after the end date.")
    return {"agent": agent or None, "date_from": date_from, "date_to": date_to, "source": source or None, "search": (search or "").strip() or None}


def _text(content) -> str:
    """Plain text of a message's content, which may be a string or a list of parts."""
    if isinstance(content, list):
        return " ".join(part.get("text") or part.get("note") or "" for part in content if isinstance(part, dict))
    return content or ""


def _excerpt(text: str) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS] + "…"


def _request_summary(message: dict | None) -> dict:
    """What this request added: the task, or the result of the tool the model asked for."""
    if not message:
        return {"kind": "", "text": ""}
    kind = {"user": "Task / instruction", "tool": "Tool result", "system": "Prompt", "assistant": "Model"}.get(message.get("role"), message.get("role", ""))
    return {"kind": kind, "text": _excerpt(_text(message.get("content")))}


@router.get("/agents")
def agents(_: CurrentUser = Depends(require(PERMISSION)), repos: Repositories = Depends(get_repos)):
    """The agent tabs with today's tokens."""
    today = {row["agent"]: row for row in repos.llm_calls.agents_today()}
    return {"agents": [{"agent": name, "tokens_today": int(today.get(name, {}).get("tokens_today", 0)),
                        "requests_today": int(today.get(name, {}).get("requests_today", 0))} for name in AGENTS],
            "tokens_today": sum(int(row["tokens_today"]) for row in today.values()),
            "requests_today": sum(int(row["requests_today"]) for row in today.values())}


@router.get("/summary")
def summary(agent: str | None = None, date_from: date | None = None, date_to: date | None = None, source: Source | None = None, search: str | None = None,
            _: CurrentUser = Depends(require(PERMISSION)), repos: Repositories = Depends(get_repos)):
    row = repos.llm_calls.usage_summary(**_filters(agent, date_from, date_to, source, search))
    return {key: float(value) if isinstance(value, Decimal) else value for key, value in row.items()}


@router.get("/calls")
def calls(page: int = Query(1, ge=1), size: int = Query(20, ge=1, le=100), agent: str | None = None, date_from: date | None = None, date_to: date | None = None,
          source: Source | None = None, search: str | None = None, _: CurrentUser = Depends(require(PERMISSION)), repos: Repositories = Depends(get_repos)):
    rows = repos.llm_calls.usage_calls(page, size, **_filters(agent, date_from, date_to, source, search))
    result = page_of(rows, page, size)
    for item in result["items"]:
        item["request"] = _request_summary(item.pop("last_message"))
        response = item.pop("response") or {}
        chosen = item.pop("tool_calls") or []
        item["tool_chosen"] = [call["name"] for call in chosen]
        # A tool call has no text: show its arguments (for submit_answer, that is the final answer).
        item["response_text"] = _excerpt(response.get("content") or "  ".join(f"{c['name']}({c['arguments']})" for c in chosen))
    return result


@router.get("/calls/{call_id}")
def call_detail(call_id: int, _: CurrentUser = Depends(require(PERMISSION)), repos: Repositories = Depends(get_repos)):
    """The full JSON of one LLM call: request (all messages, images replaced by a note) and response."""
    row = repos.llm_calls.get(call_id)
    if row is None:
        raise HTTPException(404, "LLM call not found.")
    return row
