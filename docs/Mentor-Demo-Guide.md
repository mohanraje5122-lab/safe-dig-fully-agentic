# SafeDig – Mentor Demo Guide (code map for each point)

Example Agent used for points 3–9: **Document Classifier** (decides LSBUD / GAS / ELECTRIC / WATER / OTHER).
All paths are from the repository root. Line numbers are for the current code (30 Nov 2026).

---

## ⚠️ Read first – three differences from the generic script

1. **`main.py` is not where the agents start.**
   - `backend/app/api/main.py` = the web API + screens only (FastAPI).
   - Agents and MCP servers start in **`backend/app/orchestrator/worker.py`** (run with `python -m app.orchestrator.worker`).
   - Say: "We run two processes: the API for the screens, and the agent worker."
2. **There are 7 MCP servers, not one.** Each groups related tools (mailbox, storage, pdf, analysis, knowledge, workflow, client). 26 tools in total.
3. **The "user request" is a document, not a typed question.**
   - A document arrives by email, network folder or the **Prints – Manual Feed** screen, or a user clicks **Approve for Upload**.
   - The Agent receives it as a **task** (the document's details).

---

## 1. Application Initialization

### 1.1 Loads environment variables and configuration
- **File:** `backend/app/core/config.py`
  - Line 16: `class Settings(BaseSettings):`
  - Line 17: `model_config = SettingsConfigDict(env_file=BACKEND_ROOT / ".env", extra="ignore")` → reads `backend/.env`
  - Line 19: `database_url` · Line 25: `worker_concurrency`
  - Line 35: `def get_settings()` – loads once, cached
- **File:** `backend/.env` – keys: `DATABASE_URL`, `APP_MASTER_KEY`, `JWT_SECRET`, `CORS_ORIGINS`, `WORKER_CONCURRENCY` (do not show the values on screen).
- **LLM settings are in the database**, editable in Admin → AI Settings:
  - **Table `app_settings`** (`backend/db/001_schema.sql` line 41) – row `key = 'ai_settings'`
    - Columns: `key`, `value` (jsonb), `updated_by`, `updated_at`
    - Inside `value`: `provider` (OPENAI_COMPATIBLE), `endpoint` (https://api.groq.com/openai/v1), `deployment` (model, e.g. openai/gpt-oss-120b), `enabled`, `supports_images`, `max_agent_turns`, `tool_result_chars`
    - Defaults: `backend/app/core/defaults.py` line 56 `"ai_settings": {`
  - **Table `app_secrets`** (`001_schema.sql` line 49) – row `name = 'azure_openai_api_key'` holds the Groq API key, encrypted
    - Columns: `name`, `ciphertext`, `updated_at`

### 1.2 Initializes application dependencies
- **File:** `backend/app/orchestrator/worker.py`
  - Line 184: `def main()` → Line 185: `worker = Worker()`
  - Line 46: `def __init__(self):`
    - Line 48: `self.db = Database(...)` – PostgreSQL connection pool (`backend/app/core/db.py`)
    - Line 49: `self.repos = Repositories(self.db)` – all stored-procedure calls (`backend/app/repositories/stores.py`)
    - Line 50: `self.llm = LlmGateway(self.repos)` – the Groq / Azure OpenAI client (`backend/app/agents/llm.py`)
    - Line 53: `self.hub = McpHub({...})` – the **MCP client**, with the list of 7 MCP servers (lines 54–60)
  - Line 161: `def run(self):`
    - Line 163: `load_prompts()` – loads every Agent prompt
      - File `backend/app/agents/prompts.py` line 39 `def load_prompts()`; line 15 `PROMPT_DIR` = `backend/app/prompts/`
      - Prompt files: `orchestrator.md`, `intake_agent.md`, `classifier_agent.md`, `pdf_analyst_agent.md`, `validator_agent.md`, `user_confirmation_agent.md`, `publisher_agent.md`
      - Worker log shows: `Prompt loaded: classifier_agent.md (Document Classifier Agent) used by Document Classifier (agents/classifier.py)`
    - Line 169: logs the LLM in use: `LLM: OPENAI_COMPATIBLE, model openai/gpt-oss-120b …`
    - Lines 170–171: starts the threads – pipeline Agents, Intake Agent, Publisher Agent

### 1.3 Starts the MCP servers
- **File:** `worker.py` line 165: `self.hub.start()`
- **File:** `backend/app/orchestrator/mcp_hub.py`
  - Line 40: `class McpHub:` (our MCP client)
  - Line 52: `def start(self)` → line 64 `_start_all()` → line 75 `_run_server()`
  - Line 77: `params = StdioServerParameters(command=sys.executable, args=["-m", module], ...)` – each MCP server runs as its own Python process
  - Line 79: `async with stdio_client(params)` – connects over stdio
  - Line 80: `async with ClientSession(read, write) as session:` · line 81: `await session.initialize()`
- **The 7 MCP servers** (`worker.py` lines 54–60, folder `backend/app/mcp_servers/`):
  - `mailbox_server.py`, `storage_server.py`, `pdf_server.py`, `analysis_server.py`, `knowledge_server.py`, `workflow_server.py`, `client_api_server.py`

---

## 2. MCP Tool Registration

### 2.1 All predefined tools are registered with the MCP server
- **Example file:** `backend/app/mcp_servers/analysis_server.py`
  - Line 27: `server = FastMCP("safedig-analysis")` – creates the MCP server
  - Line 84: `@server.tool()` → line 85: `def score_document_type(path: str, file_name: str) -> dict:` – registers the tool
    - Tool **name** = function name
    - Tool **description** = the function's docstring
    - Tool **parameters** = the type hints
  - Other tools in this file: line 56 `read_pages_text`, line 73 `triage_document`, line 102 `extract_document_fields`, line 123 `scan_map_questions`
  - Line 138: `server.run()` – serves the tools
- **All 26 tools by server:**
  - mailbox (2): `fetch_new_messages`, `check_message_rules`
  - storage (8): `list_stable_files`, `stage_folder_file`, `finish_folder_file`, `check_attachment`, `parse_folder_file_name`, `promote_to_store`, `file_under_order`, `discard_file`
  - pdf (4): `view_page`, `ocr_page_panel`, `zoom_map_region`, `ocr_map_region`
  - analysis (5): `read_pages_text`, `triage_document`, `score_document_type`, `extract_document_fields`, `scan_map_questions`
  - knowledge (2): `register_asset_owner`, `recent_corrections`
  - workflow (3): `get_document_facts`, `run_validation_rules`, `get_order_details`
  - client (2): `prepare_upload`, `post_payload`

### 2.2 MCP server exposes the tools for discovery and invocation
- **Discovery** – `backend/app/orchestrator/mcp_hub.py`
  - Line 83: `listed = await session.list_tools()` – MCP client asks each server for its tools
  - Line 84: `self._tools[name] = [ToolSpec(name, t.name, t.description or "", t.inputSchema) ...]` – keeps name, description and parameter schema
  - Line 98: `def find_tool(self, name)` – finds which server owns a tool
- **Shown at start-up** – `worker.py` lines 166–167: logs `MCP server analysis tools: read_pages_text, triage_document, ...`

---

## 3. User Request (in SafeDig: a document arrives)

### 3.1 User submits a task
- **Prints – Manual Feed screen** (user uploads a PDF):
  - API: `backend/app/api/routers/manual_upload.py` line 64 `@router.post("")` → line 72 `service.upload(request, file.file)`
  - Service: `backend/app/services/manual_upload.py` line 197 `self.repos.documents.create(...)`
- **Email / network folder** (Intake Agent): `backend/app/agents/intake.py`
  - Line 58 `poll_mailbox()` → line 76 `_handle_message()` · line 124 `poll_folder()` → line 141 `_handle_file()`
  - Line 202 `_store()` → line 204 `self.repos.documents.create(...)`
- **Result:** a new row in **table `documents`** (`backend/db/001_schema.sql` line 150)
  - Stored procedure: `sp_document_create` (`backend/db/002_procedures.sql` line 258)
  - Key columns: `id`, `order_no`, `original_name`, `temp_path` (PDF location), `source_type` (EMAIL / FOLDER / MANUAL), `pipeline_stage` = **`RECEIVED`**, `attempts`, `locked_at`

### 3.2 Agent receives the request
- **File:** `backend/app/orchestrator/worker.py` line 69 `def process_one(self)`
  - Line 70: `document = self.repos.documents.claim(...)` – picks the next document
    - Stored procedure `sp_document_claim` (`002_procedures.sql` line 307) – row lock, so two workers never take the same document
    - Updates `documents.locked_at`, `documents.attempts`
  - Line 41: `PIPELINE = [ClassifierAgent(), PdfAnalystAgent(), ValidatorAgent()]` · line 42 `AGENT_BY_STAGE`
  - Line 73: `agent = AGENT_BY_STAGE[document["pipeline_stage"]]` – `RECEIVED` → **Document Classifier**
  - Line 75: `run_id = self.repos.runs.start(document["id"], agent.name)`
    - **Table `agent_runs`** (`001_schema.sql` line 268; columns `action`, `tool` added lines 332–333)
    - Columns: `id`, `document_id`, `agent`, `status` (RUNNING), `action`, `tool`, `tool_calls`, `llm_tokens`, `summary`, `started_at`, `finished_at`
    - Stored procedure: `sp_agent_run_start` (`002_procedures.sql` line 573)
  - Line 76: `context.run_id = run_id` – every LLM call is logged against this run
  - Line 79: `result = agent.run(document, context)` – **hands the task to the Agent**

---

## 4. Agent Processing

### 4.1 Agent understands the requirement
- **File:** `backend/app/agents/classifier.py`
  - Line 23: `class ClassifierAgent(DocumentAgent):` · line 24 `name = "Document Classifier"` · line 25 `handles_stage = "RECEIVED"`
  - Line 27: `def run(self, document, context):`
  - Line 32: `task = {"file_name": ..., "document_name": ..., "source": ..., "page_count": ...}` – what the LLM is told
- **The Agent's instructions (prompt):** `backend/app/prompts/classifier_agent.md`
  - Line 3 `## Role` · line 6 `## Goal` · line 16 `## Available MCP tools` · line 23 `## How to work` · line 30 `## Rules` · line 35 `## Output`
  - Loaded in `classifier.py` line 42 by `prompt("classifier_agent")` (`backend/app/agents/prompts.py` line 30 `def prompt(name)`)

### 4.2 Retrieves available tool definitions through the MCP client
- **This Agent's own tools only** – `classifier.py` lines 35–38:
  ```python
  grants = [
      ToolGrant("score_document_type", {"path": path, "file_name": file_name}),
      ToolGrant("read_pages_text", {"path": path}),
      ToolGrant("view_page", {"path": path}),
  ]
  ```
  - The `{...}` part is **bound**: the Agent fills it in and it is hidden from the LLM, so the LLM can only read this one document.
  - `view_page` is offered only when "Model can read images" is on (`agent_loop.py` line 197 `_allowed`, line 283 `IMAGE_TOOLS`).
- **Tool definitions from the MCP client** – `backend/app/agents/agent_loop.py`
  - Line 223: `def _schema(self, grant)`
  - Line 225: `server, spec = self.context.tools.hub.find_tool(grant.name)` – description + parameters from the MCP server
  - Lines 226–227: removes the bound parameters
  - Line 229: builds the tool definition sent to Groq: `{"type": "function", "function": {"name": ..., "description": ..., "parameters": ...}}`
  - Line 217: `_submit_schema()` – adds the finishing tool `submit_answer`

### 4.3 Sends the request, context and available tools to the Groq LLM
- **Classifier starts the loop** – `classifier.py`:
  - Line 42: `loop = AgentLoop(context, self.name, prompt("classifier_agent"), document_id=..., order_no=...)`
  - Line 43: `outcome = loop.run(task, grants, required_keys=["doc_type", "confidence", "reason"], required_tools=["score_document_type"])`
- **Inside the loop** – `agent_loop.py`:
  - Line 102: `class AgentLoop:` · line 120 `def run(...)`
  - Lines 134–136: the messages
    - `{"role": "system", "content": prompt + how_to_finish}` – the Agent's prompt
    - `{"role": "user", "content": "Task:\n" + json.dumps(task)}` – the request
  - Line 141: `for turn in range(1, self.max_turns + 1):` – up to 8 turns
  - Line 146: `reply = self._ask(messages, schemas, turn)` → line 204 `self.context.llm.chat(messages, tools=schemas, caller=caller)`
- **The call to Groq** – `backend/app/agents/llm.py`
  - Line 117: `def chat(self, messages, tools=None, json_mode=False, caller=None)`
  - Line 123: `kwargs = {"model": self.settings["deployment"], "messages": ..., "temperature": 0}`
  - Line 125: `kwargs["tools"] = tools`
  - Line 130: `response = client.chat.completions.create(**kwargs)` ← **the HTTP request to Groq**
  - Client built at line 61 `build_client()` → line 64 `OpenAI(base_url=...)` (Groq uses the OpenAI-compatible API)

---

## 5. LLM Decision-Making

### 5.1 Groq LLM analyzes the request
- Happens at Groq. The model reads the system prompt (`classifier_agent.md`), the task and the tool list.

### 5.2 Identifies which tool is required
- The prompt tells it the order: `classifier_agent.md` → `## How to work` (line 23): "Call `score_document_type` first … `read_pages_text` when unsure."

### 5.3 Returns the tool name and the required arguments
- The reply has `message.tool_calls`, e.g. `score_document_type({})` or `read_pages_text({"first_page": 1, "last_page": 2})`.
- **Logged** – `llm.py` line 134 `self._record(...)` → line 142 `def _record` → line 148 `self._repos.llm_calls.add(...)`
  - **Table `llm_call_log`** (`001_schema.sql` line 342) – one row per LLM request
    - Columns: `id`, `agent`, `document_id`, `order_no`, `run_id`, `turn`, `provider`, `model`, `source_type`, `source_label`, `tools_offered` (line 152), `request` (line 153), `response` (line 154), `tool_calls`, `prompt_tokens`, `completion_tokens`, `total_tokens`, `duration_ms`, `status` (OK / ERROR), `error`, `created_at`
    - Stored procedure: `sp_llm_call_add` (`002_procedures.sql` line 996)
    - **Token Usage screen** (side menu, under Live Monitor) shows this table with filters and the full JSON of each call.
  - **Show it live (pgAdmin):**
    ```sql
    SELECT agent, turn, tools_offered, tool_calls, total_tokens, duration_ms, status
    FROM llm_call_log ORDER BY id DESC LIMIT 20;
    ```

---

## 6. Agent Tool Invocation

### 6.1 Agent receives the LLM's tool-call response
- `agent_loop.py` line 153: `if message.tool_calls:`

### 6.2 Identifies the selected tool
- Line 157: `if call.function.name == SUBMIT:` – the final answer (point 9)
- Otherwise line 164: `content, image = self._run_tool(call.function.name, call.function.arguments, by_name, result)`
- Line 241: `def _run_tool(...)` – refuses any tool not given to this Agent ("Tool … is not available to this agent")

### 6.3 Invokes the tool through the MCP client
- `agent_loop.py`
  - Line 248: `bound = grant.bind(...)` – adds the hidden arguments (e.g. the PDF path)
  - Line 250: `server, _ = self.context.tools.hub.find_tool(name)` – which MCP server owns it
  - Line 251: `output = self.context.tools.call(server, name, **arguments)`
- `backend/app/agents/base.py`
  - Line 16: `class ToolBelt:` · line 24 `def call(...)`
  - Line 25: `self.calls += 1` – counts tool calls
  - Line 27: `self.watcher(...)` – shows "AI chose: scoring the document type from keywords" on the **Live Monitor**
    - Updates **table `agent_runs`** columns `action`, `tool`, `tool_calls` (`sp_agent_run_progress`, `002_procedures.sql` line 584)
  - Line 28: `return self.hub.call(server, tool, arguments)`
- `backend/app/orchestrator/mcp_hub.py`
  - Line 106: `def call(...)` → line 110 `async def _call(...)`
  - Line 114: `result = await session.call_tool(tool, arguments, ...)` ← **the MCP client invokes the tool**

---

## 7. MCP Tool Execution

### 7.1 MCP server receives the tool invocation request
- The `analysis` MCP server process receives `call_tool("score_document_type", {path, file_name})` over stdio (handled by `FastMCP`, started at `analysis_server.py` line 138 `server.run()`).

### 7.2 Executes the registered tool
- `analysis_server.py` line 85: `def score_document_type(path, file_name)`
  - Reads the first pages' text (OCR if scanned)
  - Loads the keyword rules: **table `app_settings`** row `key = 'classifier_rules'` (stored procedure `sp_setting_get`, `002_procedures.sql` line 105)
  - Scores with `backend/app/analysis/classification.py` (`definitive_type`, `score_by_name`, `score_by_content`, `decide`)

### 7.3 Returns the execution result
- Returns `{"suggested_type": "GAS", "confidence": 0.97, "method": "RULES_NAME_AND_CONTENT", "file_name_scores": ..., "content_scores": ...}`
- `mcp_hub.py` line 118: `if result.isError:` – tool errors are passed back · line 121: `return result.structuredContent`

---

## 8. Result Processing

### 8.1 Agent sends the tool result back to the LLM
- `agent_loop.py`
  - Line 255: `result.records.append(ToolRecord(name, arguments, output))` – keeps every result for the Agent
  - Line 258: `def _for_model(output)` – line 261: sends only `model_view` when a tool gives one (compact), clipped to `tool_result_chars`
  - Line 165: `messages.append({"role": "tool", "tool_call_id": call.id, "content": content})` – result added to the conversation

### 8.2 LLM decides whether more tools are needed
- Back to line 141 (`for turn in range…`) → line 146 `_ask(...)` – next LLM request with the result included.
- The LLM either calls another tool (e.g. `read_pages_text`) or finishes with `submit_answer`.
- Every turn is one more row in **`llm_call_log`** (`turn` = 1, 2, 3 …).

---

## 9. Final Response

### 9.1 LLM generates the final response
- The LLM calls `submit_answer` with `{"doc_type": "GAS", "confidence": 0.92, "reason": "..."}`.
- `agent_loop.py`
  - Line 157: `if call.function.name == SUBMIT:` → `self._accept(...)` (line 181)
    - Line 183: checks every **required tool** was called (`score_document_type`)
    - Line 189: `self._parse(raw, self._keys)` – checks every required field is present
  - Lines 161–162: `result.answer = answer` / `return result`
- If the LLM is down or never answers properly: line 179 `raise AgentLlmError(...)` → the document stops and is retried (`worker.py` lines 88–89).
- If Groq's rate limit is reached (HTTP 429): `agent_loop.py` line 206 → `LlmRateLimited` → `worker.py` lines 80–82 pause the Agents; the document keeps its attempts.

### 9.2 Agent returns the response to the user
- **Agent checks and saves** – `classifier.py`
  - Line 46: `doc_type = str(outcome.answer["doc_type"]).upper()` · line 47 refuses an unknown type
  - Line 49: confidence kept between 0 and 1
  - Line 55: **safety rule** – a definitive LSBUD wording is never overruled by the LLM
  - Line 60: `context.repos.documents.set_classification(id=..., doc_type=..., confidence=..., method=...)`
    - Stored procedure `sp_document_set_classification` (`002_procedures.sql` line 350)
    - **Table `documents`** columns updated: `doc_type`, `classification_confidence`, `classification_method` (= `LLM`)
  - Line 61: `return AgentResult("CLASSIFIED", "GAS (92%) by the AI model: ...")`
- **Back in the orchestration** – `worker.py`
  - Line 91: `self.repos.runs.finish(run_id, ...)` – **table `agent_runs`**: `status` = SUCCESS, `summary`, `tool_calls`, `llm_tokens`, `finished_at` (`sp_agent_run_finish`, line 578)
  - Line 92: `self.repos.documents.advance(document["id"], "CLASSIFIED")` – **table `documents`** column `pipeline_stage` (`sp_document_advance`, line 325)
  - The next Agent (PDF Analyst) picks it up the same way.
- **What the user sees:**
  - **Live Monitor** – the Agent's run, tools used and summary (from `agent_runs`)
  - **Dashboard / Safe Dig Validation** – the document type (from `documents.doc_type`)
  - **Order page → Agent activity tab** – the summary "GAS (92%) by the AI model: …"

---

## Responsibilities (for the summary slide)

| Component | In SafeDig | File |
|---|---|---|
| Application initialization | Agent worker (API separately for screens) | `backend/app/orchestrator/worker.py` (`main`, `Worker.run`) · API: `backend/app/api/main.py` |
| MCP Server | 7 servers, 26 tools, registered with `@server.tool()` | `backend/app/mcp_servers/*_server.py` |
| MCP Client | Starts servers, discovers and invokes tools | `backend/app/orchestrator/mcp_hub.py` (`McpHub`) |
| Agent | Owns the task and the tool-calling loop | `backend/app/agents/classifier.py` (+ intake, analyst, validator, user_confirmation, publisher) and the shared loop `backend/app/agents/agent_loop.py` (`AgentLoop`) |
| Groq LLM | Reasoning and tool selection | Called from `backend/app/agents/llm.py` (`LlmGateway.chat`) |
| Agent prompts | One per Agent, point by point | `backend/app/prompts/*.md` |
| LLM audit log | Every request and response | Table `llm_call_log` |

**"Who calls the tool?"** – "The Agent invokes the selected tool through the MCP client (`McpHub`, via `ToolBelt.call`) based on the tool-call decision returned by the Groq LLM."

**The other Agents** use the same loop; only the prompt and the tools differ:

| Agent | Code | Prompt | Tools given to the LLM |
|---|---|---|---|
| Intake Agent | `agents/intake.py` | `intake_agent.md` | check_message_rules, parse_folder_file_name, check_attachment |
| Document Classifier | `agents/classifier.py` | `classifier_agent.md` | score_document_type, read_pages_text, view_page |
| PDF Analyst | `agents/analyst.py` | `pdf_analyst_agent.md` | triage_document, extract_document_fields, scan_map_questions, read_pages_text, ocr_page_panel, ocr_map_region, recent_corrections, view_page, zoom_map_region |
| Validator | `agents/validator.py` | `validator_agent.md` | run_validation_rules, get_document_facts, get_order_details |
| User Confirmation Agent | `agents/user_confirmation.py` | `user_confirmation_agent.md` | get_document_facts |
| Publisher | `agents/publisher.py` | `publisher_agent.md` | prepare_upload, post_payload |
