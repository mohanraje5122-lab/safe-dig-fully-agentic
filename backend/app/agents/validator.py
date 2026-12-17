"""Validator agent: the LLM reviews the business-rule results and decides the validation status.

Stage: ANALYZED -> DONE.

1. The orchestrator claims an ANALYZED document and calls ``ValidatorAgent.run``.
2. ``run`` loads ``prompts/validator_agent.md`` and grants the workflow tools:
   ``run_validation_rules``, ``get_document_facts`` and ``get_order_details``.
3. The LLM runs the rules, looks at the facts and the order, may add its own issues, and decides.
4. Safety guard: every rule issue is kept and the status is never better than the rules allow.
5. ``run`` saves the issues and the confirmation/upload states. When a reviewer is needed,
   the User Confirmation Agent prepares the reviewer's briefing.
"""
from __future__ import annotations

from app.agents.agent_loop import AgentLoop, ToolGrant
from app.agents.base import AgentContext, AgentResult, DocumentAgent
from app.agents.prompts import prompt
from app.agents.user_confirmation import UserConfirmationAgent
from app.analysis.validation_rules import (  # noqa: F401  (re-exported for the tests)
    ERROR, INFO, SEVERITY_ORDER, WARNING, Facts, RequiredFields, SchemeMatchesOrder, order_comes_from_pdf, status_of,
)

SEVERITIES = (ERROR, WARNING, INFO)


class ValidatorAgent(DocumentAgent):
    name = "Validator"
    handles_stage = "ANALYZED"

    def run(self, document: dict, context: AgentContext) -> AgentResult:
        repos = context.repos
        bound = {"document_id": str(document["id"])}
        task = {"document_name": document["document_name"] or document["original_name"], "doc_type": document["doc_type"], "order_no": document["order_no"]}
        grants = [ToolGrant("run_validation_rules", bound), ToolGrant("get_document_facts", bound), ToolGrant("get_order_details", bound)]

        loop = AgentLoop(context, self.name, prompt("validator_agent"), document_id=document["id"], order_no=document["order_no"], source_type=document["source_type"], source_label=document["original_name"])
        outcome = loop.run(task, grants, required_keys=["status", "extra_issues", "summary"], required_tools=["run_validation_rules"])

        # Guard: rule issues always stay; the model's own issues are added on top.
        issues = list(outcome.last("run_validation_rules")["issues"])
        for extra in outcome.answer.get("extra_issues") or []:
            severity = str(extra.get("severity", "")).upper() if isinstance(extra, dict) else ""
            if severity in SEVERITIES and str(extra.get("message", "")).strip():
                issues.append({"rule": "AgentReview", "severity": severity, "message": str(extra["message"])[:500]})
        # The status is the worst of: what the rules say, and what the model said.
        model_status = str(outcome.answer["status"]).upper()
        status = max([status_of(issues), model_status if model_status in SEVERITY_ORDER else "PASSED"], key=SEVERITY_ORDER.get)

        upload = repos.settings.get("upload_settings")
        questions = repos.questions.for_document(document["id"])
        confirmation, upload_status = self._next_states(status, questions, upload)
        repos.documents.set_validation(document_id=document["id"], rows=issues, status=status, confirmation=confirmation, upload=upload_status)

        # Human in the loop: brief the reviewer when answers need confirming.
        if confirmation == "PENDING":
            UserConfirmationAgent().brief(document, context)

        errors = sum(i["severity"] == ERROR for i in issues)
        warnings = sum(i["severity"] == WARNING for i in issues)
        summary = f"{status}: {errors} error(s), {warnings} warning(s). Confirmation {confirmation}, upload {upload_status}. {outcome.answer['summary']}"
        return AgentResult("DONE", summary, {"issues": issues, "tools_used": outcome.tools_used()}, "FAILED" if errors else "SUCCESS")

    @staticmethod
    def _next_states(status: str, questions: list[dict], upload: dict) -> tuple[str, str]:
        if not questions:
            return "NOT_REQUIRED", "NOT_READY" if status == "FAILED" else "READY"
        if all(q["user_decision"] for q in questions):
            return "CONFIRMED", "NOT_READY" if status == "FAILED" else "READY"
        if upload["require_confirmation"]:
            return "PENDING", "NOT_READY"
        return "NOT_REQUIRED", "NOT_READY" if status == "FAILED" else "READY"
