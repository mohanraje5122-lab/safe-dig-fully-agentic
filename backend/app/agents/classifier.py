"""Document Classifier agent: the LLM decides the document type, using MCP tools.

Stage: RECEIVED -> CLASSIFIED.

1. The orchestrator (worker.py) claims a RECEIVED document and calls ``ClassifierAgent.run``.
2. ``run`` loads the prompt ``prompts/classifier_agent.md`` and grants three MCP tools:
   ``score_document_type``, ``read_pages_text`` and ``view_page`` (images only).
3. ``AgentLoop`` sends prompt + task + tool list to the LLM. The LLM chooses the tools
   (usually score_document_type first, read_pages_text when unsure) and answers in JSON.
4. ``run`` checks the answer (a known type, a confidence 0-1) and saves it.
5. The orchestrator moves the document to CLASSIFIED.
"""
from __future__ import annotations

from app.agents.agent_loop import AgentLlmError, AgentLoop, ToolGrant
from app.agents.base import AgentContext, AgentResult, DocumentAgent
from app.agents.prompts import prompt
from app.analysis.classification import OTHER, TYPES, decide, definitive_type, score_by_content, score_by_name  # noqa: F401  (tests)

VALID_TYPES = (*TYPES, OTHER)


class ClassifierAgent(DocumentAgent):
    name = "Document Classifier"
    handles_stage = "RECEIVED"

    def run(self, document: dict, context: AgentContext) -> AgentResult:
        path = document["temp_path"]
        file_name = document["original_name"]

        # 1. What the LLM is told about this document. Its contents it reads through tools.
        task = {"file_name": file_name, "document_name": document["document_name"], "source": document["source_type"], "page_count": document["page_count"]}

        # 2. The tools this agent may use. The file path is bound, so the model can only read this document.
        grants = [
            ToolGrant("score_document_type", {"path": path, "file_name": file_name}),
            ToolGrant("read_pages_text", {"path": path}),
            ToolGrant("view_page", {"path": path}),
        ]

        # 3. The agentic loop: the LLM picks tools until it can answer.
        loop = AgentLoop(context, self.name, prompt("classifier_agent"), document_id=document["id"], order_no=document["order_no"], source_type=document["source_type"], source_label=document["original_name"])
        outcome = loop.run(task, grants, required_keys=["doc_type", "confidence", "reason"], required_tools=["score_document_type"])

        # 4. Check the answer before it is saved.
        doc_type = str(outcome.answer["doc_type"]).upper()
        if doc_type not in VALID_TYPES:
            raise AgentLlmError(f"The AI model returned an unknown document type: {doc_type}")
        confidence = min(max(float(outcome.answer["confidence"]), 0.0), 1.0)
        reason = str(outcome.answer["reason"])[:500]
        method = "LLM"

        # Guard: wording only an LSBUD enquiry has (a "definitive" rule) is not overruled.
        rules = outcome.last("score_document_type")
        if rules["method"] == "RULES_DEFINITIVE" and rules["suggested_type"] != doc_type:
            doc_type, confidence, method = rules["suggested_type"], rules["confidence"], "LLM_OVERRULED_BY_DEFINITIVE_RULE"
            reason = f"Definitive wording found; the AI said {outcome.answer['doc_type']}. {reason}"

        # 5. Save. The orchestrator moves the document on to CLASSIFIED.
        context.repos.documents.set_classification(id=document["id"], doc_type=doc_type, confidence=confidence, method=method)
        return AgentResult("CLASSIFIED", f"{doc_type} ({confidence:.0%}) by the AI model: {reason}", {"tools_used": outcome.tools_used(), "reason": reason})
