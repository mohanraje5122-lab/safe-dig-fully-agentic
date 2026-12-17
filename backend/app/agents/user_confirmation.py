"""User Confirmation Agent: the human-in-the-loop step.

Runs inside the Validator step when a document's answers need a reviewer. The LLM reads the
document facts (MCP ``get_document_facts``) and writes a short, prioritised briefing: what the
reviewer should check first on the Safe Dig Validation screen, and why.

The briefing is saved as this agent's run (agent_runs), so it appears in the order page's
"Agent activity" tab and on the Live Monitor. The reviewer's decisions are then recorded by the
API when they click Correct / Incorrect / Correct All.
"""
from __future__ import annotations

from app.agents.agent_loop import AgentLoop, ToolGrant
from app.agents.base import AgentContext, sub_agent_run
from app.agents.prompts import prompt

MAX_POINTS = 6


class UserConfirmationAgent:
    name = "User Confirmation Agent"

    def brief(self, document: dict, context: AgentContext) -> None:
        with sub_agent_run(context, document["id"], self.name) as run:
            task = {"document_name": document["document_name"] or document["original_name"], "doc_type": document["doc_type"], "order_no": document["order_no"]}
            grants = [ToolGrant("get_document_facts", {"document_id": str(document["id"])})]
            loop = AgentLoop(context, self.name, prompt("user_confirmation_agent"), document_id=document["id"], order_no=document["order_no"], source_type=document["source_type"], source_label=document["original_name"])
            outcome = loop.run(task, grants, required_keys=["priority", "briefing", "summary"], required_tools=["get_document_facts"])

            priority = "HIGH" if str(outcome.answer["priority"]).upper() == "HIGH" else "NORMAL"
            points = [str(p)[:300] for p in (outcome.answer["briefing"] or [])][:MAX_POINTS]
            run.summary = f"{priority} priority review. " + " | ".join(points) if points else f"{priority} priority review. {outcome.answer['summary']}"
            run.detail = {"priority": priority, "briefing": points, "summary": outcome.answer["summary"]}
