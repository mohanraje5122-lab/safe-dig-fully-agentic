# SafeDig – Agentic Flow Walkthrough

How to read: follow the steps in order and open each file while sharing the screen.
Example agent: **Document Classifier**. Every other agent works the same way.

---

## 1. The big picture

- **Orchestrator** = process owner. Plain code. Picks the next document and the agent for it.
- **Agents** = specialists. Each one asks the **LLM**, with its own prompt and its own tools.
- **MCP tools** = actions. They run in separate MCP server processes.
- The LLM decides which tool to call and in what order. The agent checks the answer and saves it.

```
Orchestrator (worker.py)
  -> Agent (e.g. classifier.py)
       -> AgentLoop (agent_loop.py)  <->  LLM (Groq / Azure OpenAI)
              |  the LLM asks for a tool
              v
         MCP tool (e.g. analysis_server.py: score_document_type)
```

Pipeline: Intake → Classifier → PDF Analyst → Validator (+ User Confirmation) → human review → Publisher.

---

## 2. Start-up: prompts are loaded

**File:** `backend/app/orchestrator/worker.py` → method `Worker.run()`

1. `load_prompts()` is called first.
   - File: `backend/app/agents/prompts.py`.
   - Reads every prompt in `backend/app/prompts/`.
   - Logs one line per prompt: "Prompt loaded: classifier_agent.md … used by Document Classifier".
   - A missing prompt stops the worker at once.
2. `self.hub.start()` starts the 7 MCP servers.
   - File: `backend/app/orchestrator/mcp_hub.py`.
   - It asks each server for its tool list (`list_tools`).
3. The worker logs each server's tools and the LLM in use (provider, model).

**Prompt files** (one per agent, written point by point):

| File | Used by |
|---|---|
| `orchestrator.md` | Orchestrator (worker.py) – loaded and logged at start-up |
| `intake_agent.md` | Intake Agent |
| `classifier_agent.md` | Document Classifier |
| `pdf_analyst_agent.md` | PDF Analyst |
| `validator_agent.md` | Validator |
| `user_confirmation_agent.md` | User Confirmation Agent |
| `publisher_agent.md` | Publisher |

Each agent prompt has: Role, Goal, **Available MCP tools**, How to work, Rules, Output.

---

## 3. The orchestrator hands a document to the Classifier

**File:** `worker.py` → method `Worker.process_one()`

1. `self.repos.documents.claim(...)`
   - Calls stored procedure `sp_document_claim`.
   - Picks one document at stage `RECEIVED` (row lock, so two workers never take the same one).
2. `AGENT_BY_STAGE["RECEIVED"]` → `ClassifierAgent`.
3. `self.repos.runs.start(...)` → new row in `agent_runs` (shown on the Live Monitor).
4. `context.run_id = run_id` → every LLM call of this run is logged against it.
5. `agent.run(document, context)` → **goes to step 4**.
6. When it returns: `runs.finish(...)` and `documents.advance(...)` → stage `CLASSIFIED`.
7. If the agent raises an error (LLM down, bad answer): the run is logged FAILED and the document is retried later; after 3 attempts it becomes `FAILED` on the Dashboard.
8. If the LLM provider says "rate limit" (HTTP 429, e.g. Groq's daily token limit): every agent pauses for the wait time the provider gives, and the document does **not** lose an attempt (`sp_document_release_rate_limited`).

---

## 4. Inside the agent

**File:** `backend/app/agents/classifier.py` → method `ClassifierAgent.run()`

1. **Task**: what the LLM is told about the document (file name, source, page count).
2. **Tools for this agent only** (`grants`):
   - `ToolGrant("score_document_type", {"path": path, "file_name": file_name})`
   - `ToolGrant("read_pages_text", {"path": path})`
   - `ToolGrant("view_page", {"path": path})`
   - The second part `{...}` is **bound**: the agent fills it in, the LLM never sees or changes it.
     So the LLM can only read *this* document.
3. **Prompt import**: `prompt("classifier_agent")` – from `app/agents/prompts.py`, reads `prompts/classifier_agent.md`.
4. **Agentic loop**:
   ```python
   loop = AgentLoop(context, self.name, prompt("classifier_agent"), document_id=..., order_no=...)
   outcome = loop.run(task, grants, required_keys=[...], required_tools=["score_document_type"])
   ```
   → **goes to step 5**.
5. **Check the answer**: known type, confidence between 0 and 1.
6. **Safety guard**: a definitive LSBUD rule is not overruled by the LLM.
7. **Save**: `documents.set_classification(...)` → stored procedure `sp_document_set_classification`.
8. Return `AgentResult("CLASSIFIED", summary)` to the orchestrator.

---

## 5. The agentic loop (shared by every agent)

**File:** `backend/app/agents/agent_loop.py` → class `AgentLoop`, method `run()`

1. Builds the tool list for the LLM from the agent's grants.
   - `_schema()` reads each tool's description and parameters from its MCP server.
   - Bound arguments are removed, so the LLM cannot set them.
   - Image tools are left out when the model cannot read images.
   - Adds the finishing tool `submit_answer`.
2. Messages sent:
   - **system** = the agent's prompt file (+ how to finish);
   - **user** = the task (JSON).
3. Loop, turn by turn (`max_agent_turns`, default 8):
   1. `_ask()` → `LlmGateway.chat()` sends prompt + messages + tool list to the LLM.
   2. The LLM replies with **tool calls** (e.g. "call score_document_type").
   3. `_run_tool()` adds the bound arguments and calls the real MCP tool through `ToolBelt.call()` → `McpHub.call()`.
   4. The tool result goes back to the LLM as a `tool` message (only its compact `model_view`).
   5. Repeat until the LLM calls `submit_answer`.
4. `_accept()` checks the final answer:
   - every **required tool** was called (else one reminder, then the run fails);
   - every **required key** is present.
5. Returns `LoopResult`: the answer + every tool result (`outcome.last("score_document_type")`).

Fully agentic: no LLM = `AgentLlmError` → the orchestrator stops the document and retries later.

---

## 6. The MCP tool runs

**File:** `backend/app/mcp_servers/analysis_server.py` → function `score_document_type()`

1. Registered as an MCP tool with `@server.tool()` on `server = FastMCP("safedig-analysis")`.
2. Reads the first pages' text (OCR if scanned), loads `classifier_rules` from the database.
3. Runs the rule scoring in `backend/app/analysis/classification.py` (`definitive_type`, `decide`).
4. Returns `{suggested_type, confidence, method, scores}` → back to the LLM.

---

## 7. Every LLM request and response is logged

**File:** `backend/app/agents/llm.py` → `LlmGateway.chat()` → `_record()`

- Table: **`llm_call_log`** (one row per LLM request).
- Stored procedure: `sp_llm_call_add`.
- Columns to show: `agent`, `document_id`, `turn`, `model`, `tools_offered`, `request`, `response`, `tool_calls`, `total_tokens`, `duration_ms`, `status`, `error`.
- Images are not stored (a note replaces them). Errors are logged too.

**Queries for the demo (pgAdmin):**

```sql
-- What each agent asked and what the LLM chose, newest first
SELECT created_at, agent, turn, tools_offered, tool_calls, total_tokens, duration_ms, status
FROM llm_call_log ORDER BY id DESC LIMIT 30;

-- The full conversation of one document, in order
SELECT agent, turn, request, response
FROM llm_call_log WHERE document_id = '<document id>' ORDER BY id;

-- Tokens and calls per agent
SELECT agent, count(*) AS calls, sum(total_tokens) AS tokens, round(avg(duration_ms)) AS avg_ms
FROM llm_call_log GROUP BY agent ORDER BY agent;
```

---

## 8. Tools per agent (each agent gets only its own)

| Agent | Code file | Prompt | MCP tools given to the LLM |
|---|---|---|---|
| Intake Agent | `agents/intake.py` | `intake_agent.md` | `check_message_rules`, `parse_folder_file_name`, `check_attachment` |
| Document Classifier | `agents/classifier.py` | `classifier_agent.md` | `score_document_type`, `read_pages_text`, `view_page`* |
| PDF Analyst | `agents/analyst.py` | `pdf_analyst_agent.md` | `triage_document`, `extract_document_fields`, `scan_map_questions`, `read_pages_text`, `ocr_page_panel`, `ocr_map_region`, `recent_corrections`, `view_page`*, `zoom_map_region`* |
| Validator | `agents/validator.py` | `validator_agent.md` | `run_validation_rules`, `get_document_facts`, `get_order_details` |
| User Confirmation | `agents/user_confirmation.py` | `user_confirmation_agent.md` | `get_document_facts` |
| Publisher | `agents/publisher.py` | `publisher_agent.md` | `prepare_upload`, `post_payload` |

\* only when "Model can read images" is on in AI Settings.

A test (`tests/test_agentic.py`) checks that each prompt's tool list matches the tools its code grants.

**MCP servers (26 tools in total)** – folder `backend/app/mcp_servers/`:

| Server | Tools |
|---|---|
| `mailbox_server.py` | fetch_new_messages, check_message_rules |
| `storage_server.py` | list_stable_files, stage_folder_file, finish_folder_file, check_attachment, parse_folder_file_name, promote_to_store, file_under_order, discard_file |
| `pdf_server.py` | view_page, ocr_page_panel, zoom_map_region, ocr_map_region |
| `analysis_server.py` | read_pages_text, triage_document, score_document_type, extract_document_fields, scan_map_questions |
| `knowledge_server.py` | register_asset_owner, recent_corrections |
| `workflow_server.py` | get_document_facts, run_validation_rules, get_order_details |
| `client_api_server.py` | prepare_upload, post_payload |

Some tools are called by the agent code itself, not by the LLM (fetching mail, storing files, filing under the order folder). They are still MCP tools.

---

## 9. Safety rules (the LLM can add, not remove)

- **Intake**: a failed mail rule or file check always rejects. The LLM may reject more.
- **Classifier**: a definitive LSBUD wording rule is not overruled.
- **PDF Analyst** (`merge_answers` in `analyst.py`):
  - the scanner's "Yes" (pipe or cable found) is never turned into "No";
  - the LLM may add a "Yes" with its evidence;
  - the LLM may raise confidence only if it actually looked at the map.
- **Validator**: every rule ERROR stays; the status is the worst of rules and LLM.
- **Publisher**: the result saved is what `post_payload` returned, never the LLM's claim.

---

## 10. The other agents in one line each

- **Intake** – `IntakeAgent._handle_message()` (mail) / `_handle_file()` (folder): LLM accepts or rejects, then `_store()` creates the document.
- **PDF Analyst** – `PdfAnalystAgent.run()`: LLM reads pages, extracts fields, scans maps, reviews answers; then `merge_answers()` and save.
- **Validator** – `ValidatorAgent.run()`: LLM runs the rules, compares with the order, adds issues; then `UserConfirmationAgent.brief()` if a reviewer is needed.
- **User Confirmation** – `UserConfirmationAgent.brief()`: LLM writes the reviewer's briefing (shown in the order page's Agent activity tab).
- **Publisher** – `PublisherAgent.publish()`: LLM prepares, checks and posts the package.

---

## 11. Settings that matter (Admin → AI Settings)

- Provider / endpoint / model: e.g. Groq `https://api.groq.com/openai/v1`, `openai/gpt-oss-120b`.
- **Model can read images**: switch **off** for text-only models such as gpt-oss-120b.
- `max_agent_turns` (8; the PDF Analyst gets 4 more) and `tool_result_chars` (6000) are in `ai_settings` (database, `app_settings`).
- **Token budget**: one document uses about 40,000 tokens across all agents (measured: Electric plan ≈ 41,000). Groq's free tier allows 200,000 tokens per day for gpt-oss-120b, so about 5 documents a day. For real volumes use a paid tier or Azure OpenAI.
