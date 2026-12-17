"""The agentic design: the LLM chooses MCP tools, and the agents' safety guards hold.

A scripted fake LLM stands in for the real model, so these tests run offline.
"""
import json
from types import SimpleNamespace

import pytest

from app.agents.agent_loop import AgentLlmError, AgentLoop, ToolGrant
from app.agents.analyst import merge_answers
from app.agents.base import AgentContext, ToolBelt
from app.agents.llm import _loggable
from app.agents.prompts import REQUIRED_PROMPTS, prompt


# ----------------------------------------------------------------- fakes
def _call(name, arguments, call_id="c1"):
    return SimpleNamespace(id=call_id, function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))


def _reply(content="", tool_calls=None):
    return SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=tool_calls or []), tokens=10)


class FakeLlm:
    """Returns scripted replies in order and remembers what it was sent."""

    def __init__(self, replies, available=True, images=False):
        self.replies, self.available, self.can_see_images = list(replies), available, images
        self.settings = {"max_agent_turns": 6, "tool_result_chars": 2000}
        self.requests = []

    def chat(self, messages, tools=None, caller=None):
        self.requests.append({"messages": [dict(m) for m in messages], "tools": tools, "caller": caller})
        return self.replies.pop(0)


class FakeHub:
    """Two MCP tools: one reads a file (path must be bound), one gives page images."""

    SPECS = {
        "read_pages_text": SimpleNamespace(description="Read pages", input_schema={"properties": {"path": {"type": "string"}, "first_page": {"type": "integer"}}, "required": ["path"]}),
        "view_page": SimpleNamespace(description="See a page", input_schema={"properties": {"path": {"type": "string"}, "page": {"type": "integer"}}, "required": ["path", "page"]}),
    }

    def __init__(self):
        self.calls = []

    def find_tool(self, name):
        return "analysis", self.SPECS[name]

    def call(self, server, tool, arguments):
        self.calls.append((tool, arguments))
        return {"pages": [{"page": 1, "text": "Cadent gas plan"}]}


def _context(llm):
    return AgentContext(repos=None, tools=ToolBelt(FakeHub()), llm=llm)


# ------------------------------------------------------------- the agent loop
def test_llm_chooses_a_tool_and_bound_arguments_stay_hidden():
    llm = FakeLlm([_reply(tool_calls=[_call("read_pages_text", {"first_page": 1, "path": "C:/secret.pdf"})]),
                   _reply('{"doc_type": "GAS", "confidence": 0.95, "reason": "Cadent"}')])
    context = _context(llm)
    result = AgentLoop(context, "Document Classifier", "prompt").run({"file": "a.pdf"}, [ToolGrant("read_pages_text", {"path": "D:/doc.pdf"})], ["doc_type", "confidence", "reason"])

    assert result.answer["doc_type"] == "GAS" and result.tools_used() == ["read_pages_text"]
    assert context.tools.hub.calls == [("read_pages_text", {"first_page": 1, "path": "D:/doc.pdf"})]  # the model's path was ignored
    schema = llm.requests[0]["tools"][0]["function"]["parameters"]
    assert "path" not in schema["properties"] and schema["required"] == []
    assert llm.requests[0]["caller"].agent == "Document Classifier" and llm.requests[1]["caller"].turn == 2


def test_image_tools_are_offered_only_to_models_that_see_images():
    llm = FakeLlm([_reply('{"ok": 1}')])
    AgentLoop(_context(llm), "PDF Analyst", "p").run({}, [ToolGrant("read_pages_text", {"path": "x"}), ToolGrant("view_page", {"path": "x"})], ["ok"])
    assert [t["function"]["name"] for t in llm.requests[0]["tools"]] == ["read_pages_text", "submit_answer"]


def test_model_finishes_by_calling_submit_answer():
    llm = FakeLlm([_reply(tool_calls=[_call("submit_answer", {"doc_type": "WATER", "confidence": 0.9, "reason": "Thames Water"})])])
    result = AgentLoop(_context(llm), "Document Classifier", "p").run({}, [], ["doc_type", "confidence", "reason"])
    assert result.answer["doc_type"] == "WATER"
    assert "submit_answer" in llm.requests[0]["messages"][0]["content"]  # the loop tells the model how to finish


def test_rate_limit_becomes_a_pause_not_a_failure():
    from app.agents.agent_loop import LlmRateLimited, retry_after_seconds

    class RateLimited(Exception):
        status_code = 429

    class Limited(FakeLlm):
        def chat(self, messages, tools=None, caller=None):
            raise RateLimited("Rate limit reached on tokens per day (TPD). Please try again in 4m23.52s.")

    with pytest.raises(LlmRateLimited) as caught:
        AgentLoop(_context(Limited([])), "PDF Analyst", "p").run({}, [], ["x"])
    assert 264 <= caught.value.retry_after <= 265
    assert retry_after_seconds("no hint") == 60.0


def test_groq_rejected_answer_is_recovered():
    from app.agents.agent_loop import _recover_rejected_answer

    error = type("BadRequest", (Exception,), {})()
    error.body = {"error": {"code": "tool_use_failed", "failed_generation": '{"name": "json", "arguments": {"doc_type": "GAS"}}'}}
    assert json.loads(_recover_rejected_answer(error).message.content) == {"doc_type": "GAS"}
    assert _recover_rejected_answer(RuntimeError("timeout")) is None


def test_no_llm_stops_the_document():
    with pytest.raises(AgentLlmError, match="not configured"):
        AgentLoop(_context(FakeLlm([], available=False)), "Validator", "p").run({}, [], ["status"])


def test_required_tool_is_asked_for_once_then_the_run_fails():
    llm = FakeLlm([_reply('{"status": "PASSED"}'), _reply('{"status": "PASSED"}')])
    with pytest.raises(AgentLlmError, match="required tool"):
        AgentLoop(_context(llm), "Validator", "p").run({}, [ToolGrant("read_pages_text", {"path": "x"})], ["status"], required_tools=["read_pages_text"])
    assert "must call: read_pages_text" in llm.requests[1]["messages"][-1]["content"]


def test_a_reply_without_json_is_asked_again():
    llm = FakeLlm([_reply("It is a gas plan."), _reply('Sure: {"doc_type": "GAS"}')])
    assert AgentLoop(_context(llm), "Document Classifier", "p").run({}, [], ["doc_type"]).answer == {"doc_type": "GAS"}


def test_unknown_tool_is_refused_and_the_model_is_told():
    llm = FakeLlm([_reply(tool_calls=[_call("post_payload", {})]), _reply('{"status": "FAILED"}')])
    context = _context(llm)
    AgentLoop(context, "Publisher", "p").run({}, [ToolGrant("read_pages_text", {"path": "x"})], ["status"])
    assert context.tools.hub.calls == [] and "not available" in llm.requests[1]["messages"][-1]["content"]


# --------------------------------------------------------- safety: add, not remove
def _scanned(answer, confidence=0.9, key="gas_hp"):
    return {"question_key": key, "question": "HP gas?", "scan_answer": answer, "confidence": confidence, "source": "SCAN", "reason": "scan", "evidence": [],
            "triggers_htp": True, "sort_order": 1, "needs_vision": False}


def test_llm_cannot_turn_a_scanner_yes_into_no():
    merged = merge_answers([_scanned("Yes")], [{"question_key": "gas_hp", "answer": "No", "confidence": 0.99, "reason": "nothing"}], model_saw_map=True, min_confidence=0.6)
    assert merged[0]["scan_answer"] == "Yes" and "scanner finding stands" in merged[0]["reason"]


def test_llm_can_add_a_yes_with_its_page():
    merged = merge_answers([_scanned("No")], [{"question_key": "gas_hp", "answer": "Yes", "confidence": 0.8, "reason": "amber line on page 3"}], model_saw_map=False, min_confidence=0.6)
    assert merged[0]["scan_answer"] == "Yes" and merged[0]["source"] == "AI" and merged[0]["evidence"][0]["page"] == 3


def test_llm_cannot_raise_confidence_without_seeing_the_map():
    merged = merge_answers([_scanned("No", 0.55)], [{"question_key": "gas_hp", "answer": "No", "confidence": 0.95, "reason": "text only"}], model_saw_map=False, min_confidence=0.6)
    assert merged[0]["confidence"] == 0.55
    seen = merge_answers([_scanned("No", 0.55)], [{"question_key": "gas_hp", "answer": "No", "confidence": 0.95, "reason": "looked"}], model_saw_map=True, min_confidence=0.6)
    assert seen[0]["confidence"] == 0.9


# ------------------------------------------------------------- validator guard
def test_validator_keeps_rule_errors_even_if_the_llm_says_passed(monkeypatch):
    from app.agents import validator

    saved = {}
    llm = FakeLlm([_reply(tool_calls=[_call("run_validation_rules", {})]), _reply('{"status": "PASSED", "extra_issues": [{"severity": "WARNING", "message": "Site differs"}], "summary": "ok"}')])
    hub = FakeHub()
    hub.find_tool = lambda name: ("workflow", SimpleNamespace(description="", input_schema={"properties": {"document_id": {}}, "required": ["document_id"]}))
    hub.call = lambda server, tool, arguments: {"rule_status": "FAILED", "issues": [{"rule": "OrderNumberPresent", "severity": "ERROR", "message": "No order"}]}
    repos = SimpleNamespace(settings=SimpleNamespace(get=lambda key: {"require_confirmation": True}), questions=SimpleNamespace(for_document=lambda _id: []),
                            documents=SimpleNamespace(set_validation=lambda **kw: saved.update(kw)))
    context = AgentContext(repos=repos, tools=ToolBelt(hub), llm=llm)
    document = {"id": "d1", "document_name": "Gas", "original_name": "g.pdf", "doc_type": "GAS", "order_no": None, "source_type": "EMAIL"}

    result = validator.ValidatorAgent().run(document, context)
    assert saved["status"] == "FAILED" and [i["rule"] for i in saved["rows"]] == ["OrderNumberPresent", "AgentReview"]
    assert result.status == "FAILED"


# ------------------------------------------------------------------ prompts & log
def test_every_prompt_file_exists_and_is_point_by_point():
    for name in REQUIRED_PROMPTS:
        text = prompt(name)
        assert text.startswith("# ") and text.count("\n- ") + text.count("\n1. ") >= 3, name


def test_each_prompt_lists_exactly_the_tools_its_agent_grants():
    """Agent-wise tools: the prompt's "Available MCP tools" list matches the ToolGrant(...) calls in the agent's code."""
    import re
    from pathlib import Path

    agents = Path(__file__).resolve().parent.parent / "app" / "agents"
    files = {"intake_agent": "intake.py", "classifier_agent": "classifier.py", "pdf_analyst_agent": "analyst.py", "validator_agent": "validator.py",
             "user_confirmation_agent": "user_confirmation.py", "publisher_agent": "publisher.py"}
    for prompt_name, code_file in files.items():
        section = prompt(prompt_name).split("## Available MCP tools")[1].split("\n## ")[0]
        listed = set(re.findall(r"^- `(\w+)`", section, re.M)) - {"submit_answer"}
        granted = set(re.findall(r'ToolGrant\("(\w+)"', (agents / code_file).read_text(encoding="utf-8")))
        assert listed == granted, f"{prompt_name}: prompt lists {sorted(listed)}, code grants {sorted(granted)}"


def test_logged_request_keeps_text_and_drops_images():
    message = {"role": "user", "content": [{"type": "text", "text": "Map"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + "A" * 4000}}]}
    logged = _loggable(message)
    assert logged["content"][0]["text"] == "Map" and logged["content"][1]["type"] == "image" and "not stored" in logged["content"][1]["note"]


# ------------------------------------------- no LLM call when the rules already decide
class NoLlm(FakeLlm):
    """Fails the test if the agent asks the model anything."""

    def chat(self, messages, tools=None, caller=None):
        raise AssertionError("The LLM should not have been called.")


class RecordingTools:
    def __init__(self, results):
        self.results, self.calls, self.watcher, self.hub = results, [], None, None

    def call(self, server, tool, **arguments):
        self.calls.append(tool)
        return self.results[tool]

    def note(self, action):
        pass


def _intake(results):
    from app.agents.intake import IntakeAgent

    events = []
    repos = SimpleNamespace(intake=SimpleNamespace(add_event=lambda **kw: events.append(kw), message_seen=lambda *a: False))
    tools = RecordingTools(results)
    return IntakeAgent(AgentContext(repos=repos, tools=tools, llm=NoLlm([]))), tools, events


def test_mail_failing_the_rules_is_rejected_without_the_llm():
    agent, tools, events = _intake({"check_message_rules": {"passed": False, "outcome": "REJECTED", "reason": "Sender domain x.com is blocked."}, "discard_file": {}})
    message = {"ref": "m1", "sender": "a@x.com", "subject": "Safe Dig", "body": "", "auth_results": "", "spam_flag": "", "recipients": [], "sent_at": None,
               "attachments": [{"name": "a.pdf", "path": "q/a.pdf", "size": 10}]}
    agent._handle_message({"id": "mb", "name": "Box", "email_address": "box@y.com", "assigned_user_id": None}, message)
    assert events[0]["outcome"] == "REJECTED" and "blocked" in events[0]["reason"] and tools.calls == ["check_message_rules", "discard_file"]


def test_folder_file_with_a_wrong_name_is_rejected_without_the_llm():
    agent, tools, events = _intake({"parse_folder_file_name": {"matches": False, "reason": "File name must be OrderNo_DocumentName_UserId."}, "finish_folder_file": {"ok": True}})
    agent._handle_file({"id": "f1", "name": "Inbox", "post_action": "MOVE", "path": "x"}, {"name": "notes.txt", "size": 9})
    assert events[0]["outcome"] == "REJECTED" and "stage_folder_file" not in tools.calls


def test_other_document_with_a_known_order_skips_the_llm():
    from app.agents.analyst import PdfAnalystAgent

    repos = SimpleNamespace(documents=SimpleNamespace(set_ocr_status=lambda *a: None))
    document = {"id": "d1", "doc_type": "OTHER", "temp_path": "x.pdf", "order_no": "5003659058", "document_name": "Invoice", "original_name": "i.pdf", "source_type": "FOLDER", "page_count": 1}
    result = PdfAnalystAgent().run(document, AgentContext(repos=repos, tools=RecordingTools({}), llm=NoLlm([])))
    assert result.next_stage == "ANALYZED"
