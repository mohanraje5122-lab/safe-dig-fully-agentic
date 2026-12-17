"""Publisher agent: the LLM checks and sends an approved order to the client, using MCP tools.

Runs in the orchestrator's publish loop for each order queued by "Approve for Upload" (or AUTO mode).

1. ``publish`` loads ``prompts/publisher_agent.md`` and grants ``prepare_upload`` and ``post_payload``.
2. The LLM builds the package, checks it and decides to send it (or reports why not).
3. The outcome saved is what ``post_payload`` actually returned, never only the model's claim.
4. Documents are marked UPLOADED or FAILED and the attempt is written to upload_logs.
"""
from __future__ import annotations

import logging
from pathlib import Path

from app.agents.activity import progress_reporter
from app.agents.agent_loop import AgentLoop, LlmRateLimited, LoopResult, ToolGrant, computed
from app.agents.base import AgentContext
from app.agents.prompts import prompt

log = logging.getLogger(__name__)


class PublisherAgent:
    name = "Publisher"

    def __init__(self, context: AgentContext):
        self.context = context
        self.repos = context.repos

    def publish(self, documents: list[dict]) -> None:
        """Deliver one order's claimed documents as a single transaction with the client."""
        ids = [str(d["id"]) for d in documents]
        order_no = documents[0]["order_no"]
        triggered_by = documents[0]["upload_triggered_by"] or "SYSTEM"
        config = self.repos.uploads.integration()
        run_ids = [self.repos.runs.start(d["id"], self.name) for d in documents]
        self.context.tools.watcher = progress_reporter(self.repos, run_ids)
        self.context.run_id = run_ids[0]

        task = {"order_no": order_no, "documents": [{"document_name": d["document_name"] or d["original_name"], "doc_type": d["doc_type"]} for d in documents],
                "approved_by": triggered_by}
        grants = [ToolGrant("prepare_upload", {"order_no": order_no, "document_ids": ids}), ToolGrant("post_payload", _bind_payload)]
        loop = AgentLoop(self.context, self.name, prompt("publisher_agent"), document_id=ids[0], order_no=order_no,
                         source_type=documents[0]["source_type"], source_label=f"Order {order_no} ({len(ids)} document(s))")
        model_summary = ""
        try:
            outcome = loop.run(task, grants, required_keys=["status", "summary"], required_tools=["prepare_upload"])
            model_summary = str(outcome.answer["summary"])[:500]
            # The truth is the tool's result. No post means nothing was sent.
            result = outcome.last("post_payload") or {"ok": False, "http_status": None, "attempts": 0, "response": f"Not sent by the Publisher: {model_summary}"}
        except LlmRateLimited as exc:
            result = loop.result.last("post_payload")
            if result is None:  # nothing was sent: put the order back in the queue for after the pause
                self.repos.uploads.mark(ids, "QUEUED", f"Waiting for the AI rate limit: {exc}"[:1000])
                for run_id in run_ids:
                    self.repos.runs.finish(run_id, "FAILED", f"Paused by the AI rate limit; the order stays queued. {exc}"[:2000], {}, self.context.tools.calls, self.context.tokens_used)
                raise
        except Exception as exc:
            log.exception("Upload failed for order %s", order_no)
            result = loop.result.last("post_payload") or {"ok": False, "http_status": None, "attempts": 0, "response": str(exc)[:2000]}
        finally:
            prepared = loop.result.last("prepare_upload")
            if prepared:  # the package holds the PDFs as Base64, so it is not kept
                Path(prepared["payload_path"]).unlink(missing_ok=True)

        status = "UPLOADED" if result["ok"] else "FAILED"
        self.repos.uploads.mark(ids, status, None if result["ok"] else result["response"])
        self.repos.uploads.add_log(
            order_no=order_no, document_ids=ids, upload_format=config["upload_format"], endpoint_url=config["endpoint_url"], status=status,
            http_status=result["http_status"], attempts=result["attempts"], response=result["response"], triggered_by=triggered_by,
        )
        summary = f"{status} via {config['upload_format']}, HTTP {result['http_status']}, {result['attempts']} attempt(s). {model_summary}".strip()
        for run_id in run_ids:
            self.repos.runs.finish(run_id, "SUCCESS" if result["ok"] else "FAILED", summary, {"response": result["response"]}, self.context.tools.calls, self.context.tokens_used)


@computed(hides=("payload_path",))
def _bind_payload(arguments: dict, so_far: LoopResult) -> dict:
    """post_payload sends the package prepare_upload built, and only once."""
    prepared = so_far.last("prepare_upload")
    if prepared is None:
        raise ValueError("Call prepare_upload first.")
    if so_far.last("post_payload") is not None:
        raise ValueError("The package was already sent. Report the result.")
    return {"payload_path": prepared["payload_path"]}
