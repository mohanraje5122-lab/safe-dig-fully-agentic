# SafeDig Agent: Knowledge Base

> **For the AI assistant reading this file.** This is the full technical and functional reference for the SafeDig Agent application. Use it to answer questions from developers, managers and reviewers. Answer from this document. When something is not covered here, say so instead of guessing. Quote file paths, table names and stored-procedure names exactly as written here. Explain simply for managers and in detail for developers.

Last updated: 27 Nov 2026. Repository: `safe-dig-agent` (folders `backend`, `frontend`, `demo_client`).

---

## 1. What the application does (one paragraph)

SafeDig Agent automates the "safe dig" document check for utility-plan orders. Before anyone digs, an order collects documents: an **LSBUD** enquiry confirmation (LinesearchbeforeUdig) plus **Gas**, **Electric** and **Water** network plans and other documents. The application picks these documents up automatically from **mailboxes** and **network folders**, or a user feeds them in by hand (**Prints – Manual Feed** screen). A chain of **AI agents** then classifies each PDF, reads it (text + OCR), scans the maps for pipes and cables by colour, answers a **validation questionnaire** (for example "Are there high-pressure gas lines?"), and runs **validation rules**. A reviewer confirms the answers on the **Safe Dig Validation** screen. Finally the **Publisher** agent sends the order's documents and answers as JSON to the **client's Safe-Dig API**. Every step is logged.

**Business value:** less manual checking of plans, consistent answers, nothing missed (any positive finding answers "Yes"), full audit trail, and the system learns from reviewer corrections.

---

## 2. Technology stack

| Layer | Technology | Why |
|---|---|---|
| Frontend (UI) | **React 18 + Vite**, plain CSS, `lucide-react` icons, `react-router-dom` | Fast single-page app. Built into `frontend/dist` and served by the API. |
| API | **Python FastAPI** + Uvicorn | REST API under `/api`, JWT authentication. |
| Worker (agents) | Python process `app.orchestrator.worker` | Runs the agent pipeline, intake and publishing in background threads. |
| Tools for agents | **MCP servers** (Model Context Protocol, `mcp` / FastMCP) | Each capability (mail, storage, PDF, knowledge, client API) is a separate tool server the agents call. |
| Database | **PostgreSQL** with **stored procedures** (`sp_*` functions), `psycopg 3` connection pool | All data access goes through stored procedures. |
| PDF | **PyMuPDF** (`pymupdf`) | Read text, words with positions, render pages to images. |
| Image analysis | **OpenCV** (`opencv-python-headless`) + NumPy | Detect coloured pipelines/cables, shaded areas, warning boxes on maps. |
| OCR | **RapidOCR** (`rapidocr-onnxruntime`, ONNX Runtime) | Reads text from scanned pages, offline, no cloud call. |
| AI / LLM | Any **OpenAI-compatible** endpoint (Azure OpenAI, Groq, OpenRouter, OpenAI) via the `openai` SDK | Second opinion on document type, map vision questions, spam check, owner discovery. Optional. |
| Mail | IMAP (`imaplib`) or **Microsoft Graph** (`httpx`) | Read mailbox; mail is opened read-only (stays unread). |
| Network shares | `smbprotocol` | UNC folder paths that need a username and password. |
| Security | `bcrypt` (passwords), `PyJWT` (HS256 tokens), `cryptography` **Fernet** (secrets encrypted at rest) | |
| Demo client | `demo_client/app.py` (FastAPI) | A fake client Safe-Dig API for testing uploads (port 8100). |

Ports used in development: API + UI **8010**, demo client **8100**, Vite dev server **5173** (only during development).

---

## 3. Architecture

```
Document sources                Agent worker (Python)                       Data / outputs
----------------                ----------------------                       --------------
Mailbox (IMAP/Graph) --\        Intake Agent  (intake thread)               PostgreSQL (tables + stored procedures)
Network folder -------- >-----> Classifier -> PDF Analyst (+AI Vision)  <--> Web portal: React UI + FastAPI
Manual Feed (web UI) --/        -> Validator -> [Human review] -> Publisher --> Client Safe-Dig API (HTTP POST JSON)
                                      |   calls tools on
                                      v
                                MCP tool servers: mailbox, storage, pdf (x2), knowledge, client
                                      |   use
                                      v
                                PyMuPDF, OpenCV, RapidOCR, LLM gateway
```

**Three processes run:**
1. **API server**: `python -m uvicorn app.api.main:app --host 0.0.0.0 --port 8010` (also serves the built UI from `frontend/dist`).
2. **Worker**: `python -m app.orchestrator.worker`. It starts the MCP servers as child processes, then runs threads:
   - `pipeline-N` threads (count = `WORKER_CONCURRENCY`, default 2): claim a document and run the agent for its stage.
   - `intake` thread: every 5 s polls the mailboxes and folders that are due.
   - `publish` thread: sends queued orders to the client (and queues READY documents automatically in AUTO mode).
   - heartbeat every 10 s (Live Monitor shows "Agents online").
3. **Demo client** (testing only): `python -m uvicorn demo_client.app:app --port 8100`.

**Why it is robust:** document state lives in PostgreSQL, not in memory. Documents are claimed with `FOR UPDATE SKIP LOCKED`, so several workers never process the same document. A crash loses nothing; a stage is retried up to `MAX_STAGE_ATTEMPTS` (3); a lock older than `STAGE_LOCK_MINUTES` (30) is taken over.

**Is it "agentic"?** Yes – fully, since the agentic redesign (Nov 2026). The **orchestrator** (plain code, `worker.py`) owns the workflow: it picks the next document, hands it to the agent for its stage, moves it on and retries on failure. **Every agent uses the LLM**: it sends its own prompt (Markdown file in `backend/app/prompts/`) plus only its own MCP tools to the LLM; the LLM decides which tools to call and in what order, then submits its final answer with the `submit_answer` tool. The shared loop is `backend/app/agents/agent_loop.py` (`AgentLoop`). The agent code then applies safety guards ("the LLM can add, not remove") and saves the result. **Every LLM request and response is logged** in table `llm_call_log` with the agent name. If the LLM is unavailable or answers badly, the document **stops** (no rule fallback) and is retried; after 3 attempts it shows as FAILED. Walkthrough for presenting: `docs/Agentic-Flow-Walkthrough.md`.

---

## 4. End-to-end flow

1. **Arrival**
   - *Email:* Intake Agent checks each due mailbox. Only mail whose **subject matches** the Safe Dig pattern (`intake_rules.subject_regex`, default `safe\s*dig`) is downloaded; other mail is never fetched or logged. Then: body rules, must have attachments, spam rules (blocked/allowed domains, server spam flag, SPF/DKIM/DMARC failure, blocked keywords) and an optional **AI spam check**. Accepted mail is saved to `email_messages`; each PDF attachment becomes a document. The order number of an emailed document is **not** taken from the email; it is read from the PDF later (Scheme/Reference).
   - *Folder:* file name must be `OrderNo_DocumentName_UserId.pdf` (regex `folder_name_regex`). Order number and owner come from the name. After processing the file is moved (`post_action = MOVE`) or kept (`KEEP`).
   - *Manual Feed:* user uploads PDFs on the **Prints – Manual Feed** screen with an order number. The app reads the order number printed in the PDF; if it differs from the one entered, the upload is refused and the user is told (they can upload under the printed number). Duplicate files for the same order are refused.
2. **File checks** (all sources): allowed extension (pdf), size limit (`max_attachment_mb`, 60 MB), valid/not password-protected PDF, SHA-256 duplicate check per order. File stored under `storage/documents/YYYY/MM/DD/<OrderNo or NoOrder>/`. Row created in `documents` with `pipeline_stage = RECEIVED`. Intake event logged.
3. **Classifier Agent** (stage RECEIVED → CLASSIFIED): decides LSBUD / GAS / ELECTRIC / WATER / OTHER.
4. **PDF Analyst Agent** (CLASSIFIED → ANALYZED): triages pages (MAP / LETTER / LEGEND etc.), OCRs scanned pages, extracts fields, matches the asset owner, scans maps, answers questions (with optional **AI Vision** sub-agent).
5. **Validator Agent** (ANALYZED → DONE): runs 9 rules, sets validation, confirmation and upload statuses.
6. **Human review** on **Safe Dig Validation → order page**: reviewer marks each answer **Correct** / **Incorrect** (with correct answer, page number, detailed comment) or uses **Correct All**. Corrections are stored as learning data.
7. **Upload**: in **MANUAL** mode the user clicks **Approve for Upload (n)**; in **AUTO** mode READY documents are queued automatically. The **Publisher** builds one JSON per order and POSTs it to the client API (PDF as Base64, or as a file path on a shared folder). Result logged in `upload_logs`.

---

## 5. The agents in detail

Every agent: own prompt file + own MCP tools → `AgentLoop` (LLM chooses tools, finishes with `submit_answer`) → safety guard → save.

| Agent | File / prompt | Stage | LLM's tools | What happens / safety guard |
|---|---|---|---|---|
| Intake Agent | `agents/intake.py` / `intake_agent.md` | before RECEIVED | `check_message_rules` (mail), `parse_folder_file_name` (folder), `check_attachment` | LLM accepts or rejects each mail/file. A failed rule or file check always rejects; the LLM may reject more ("AI intake check: …"). Accepted files are stored (`promote_to_store`), a `documents` row is created, `intake_events` logged. If the LLM is down the mail stays unread / the file stays in the folder and is retried. |
| Document Classifier | `agents/classifier.py` / `classifier_agent.md` | RECEIVED → CLASSIFIED | `score_document_type`, `read_pages_text`, `view_page`* | LLM decides LSBUD/GAS/ELECTRIC/WATER/OTHER with confidence and reason (`classification_method = LLM`). A definitive LSBUD wording rule is never overruled. |
| PDF Analyst | `agents/analyst.py` / `pdf_analyst_agent.md` | CLASSIFIED → ANALYZED | `triage_document`, `extract_document_fields`, `scan_map_questions`, `read_pages_text`, `ocr_page_panel`, `ocr_map_region`, `recent_corrections`, `view_page`*, `zoom_map_region`* | LLM reads the document, extracts fields (LSBUD details + affected members into `job_lsbud_asset_owner`), runs the map scan, names an unknown owner, reviews answers. `merge_answers`: scanner "Yes" never becomes "No"; LLM may add a "Yes"; confidence can rise only if the LLM saw the map. Files the PDF under its order; removes duplicates. Gets 4 extra turns. |
| Validator | `agents/validator.py` / `validator_agent.md` | ANALYZED → DONE | `run_validation_rules`, `get_document_facts`, `get_order_details` | LLM runs the rules, compares with the order, may add issues (rule name `AgentReview`). Every rule issue stays; status = worst of rules and LLM. |
| User Confirmation Agent | `agents/user_confirmation.py` / `user_confirmation_agent.md` | inside the Validator step, when confirmation is PENDING | `get_document_facts` | LLM writes a prioritised reviewer briefing (HIGH/NORMAL, up to 6 points), saved as its `agent_runs` row (order page → Agent activity). |
| Publisher | `agents/publisher.py` / `publisher_agent.md` | after approval | `prepare_upload`, `post_payload` | LLM builds and checks the package, then posts it. The saved result is what `post_payload` returned, never the LLM's claim. |

\* only when "Model can read images" is on (AI Settings). The orchestrator has its own prompt `orchestrator.md`, loaded and logged at start-up (it is plain code and does not call the LLM).

Shared pieces: `agents/agent_loop.py` (the LLM ↔ MCP tool loop), `agents/prompts.py` (loads prompts at start-up), `agents/base.py` (`AgentContext`, `ToolBelt`), `agents/llm.py` (LLM gateway + `llm_call_log`), `agents/activity.py` (Live Monitor action text). Deterministic engines the tools use: `analysis/extractors.py`, `analysis/classification.py`, `analysis/validation_rules.py`, `analysis/resolver.py`, `vision/map_scanner.py`, `vision/ocr.py`, `services/mail_rules.py`, `services/upload_payload.py`.

**How map questions are answered** (`backend/app/analysis/resolver.py`): "any positive finding gives Yes, because a missed asset is the costlier mistake."
- Scanner signal found (e.g. amber line) → **Yes**, confidence 0.72–0.93 by signal (+0.05 if AI agrees), source `SCAN` or `SCAN+AI`.
- Only AI says Yes (≥ `min_vision_confidence` 0.6) → **Yes**, source `AI`.
- Nothing found and AI checked → **No** (0.9, or 0.82 for vision-only questions).
- Nothing found, question needs vision, AI off → **No** with 0.55 confidence and "please review".
- No map page in the document → **Unknown**.

**HTP Team Required** (`sp_document_recompute_htp`): Yes when any question with `triggers_htp = true` has a final answer other than "No".

**Map scanning** (`backend/app/vision/map_scanner.py`, settings in `vision/profile.py` → `app_settings.scan_profile`): isolates the map from legend/title block, then measures colour lines (HSV ranges), shaded areas, symbols and red warning boxes. Legends and letters are never counted. Colours and thresholds are editable in Admin → Validation without code changes.

---

## 6. MCP servers and their tools

All in `backend/app/mcp_servers/`. Started by `backend/app/orchestrator/mcp_hub.py` when the worker starts.

7 servers, **26 registered tools** (reduced from 28, coarser and agent-facing). Tools are registered with `@server.tool()` on a `FastMCP(...)` server; the worker's `McpHub` starts every server as a child process and reads its tool list.

| Server | File | Tools | Purpose |
|---|---|---|---|
| mailbox | `mailbox_server.py` (+ `mail_providers.py`) | `fetch_new_messages`, `check_message_rules` | Read unseen Safe Dig mail (IMAP or Graph) into quarantine; run the configured mail rules. |
| storage | `storage_server.py` (+ `file_sources.py`) | `list_stable_files`, `stage_folder_file`, `finish_folder_file`, `check_attachment`, `parse_folder_file_name`, `promote_to_store`, `file_under_order`, `discard_file` | Folder intake (local and UNC), file checks, quarantine, filing into `YYYY/MM/DD/OrderNo`. |
| pdf (×2) | `pdf_server.py` | `view_page`, `ocr_page_panel`, `zoom_map_region`, `ocr_map_region` | Page images and OCR of parts of a page. Low-level helpers (triage, words, scanner) are plain functions used in-process. |
| analysis (×2) | `analysis_server.py` | `read_pages_text`, `triage_document`, `score_document_type`, `extract_document_fields`, `scan_map_questions` | Document-level reading, type suggestion, field extraction and map questionnaire. Returns a compact `model_view` for the LLM and full data for the agent to save. |
| knowledge | `knowledge_server.py` | `register_asset_owner`, `recent_corrections` | Add a new owner; past reviewer corrections (learning memory). |
| workflow | `workflow_server.py` | `get_document_facts`, `run_validation_rules`, `get_order_details` | Document and order facts; the business validation rules. |
| client | `client_api_server.py` | `prepare_upload`, `post_payload` | Build the client JSON (Base64 or PATH delivery) and POST it with retries. |

Bound arguments: the agent fills in file paths, document ids and order numbers; they are hidden from the LLM, so it can only act on its own document. Admin "Test" buttons and Manual upload call some server functions directly in-process.

---

## 7. Where AI (LLM) is used, and what happens without it

LLM gateway: `backend/app/agents/llm.py`. Configured in **Admin → AI Settings** (`app_settings.ai_settings`; API key stored encrypted in `app_secrets` as `azure_openai_api_key`).

- **Provider**: `AZURE` (Azure OpenAI deployment URL + API version) or `OPENAI_COMPATIBLE` (any base URL: Groq `https://api.groq.com/openai/v1`, OpenRouter, OpenAI…). Model/deployment name configurable.
- **"Model can read images"** toggle: if off, vision features are skipped automatically (text-only models such as many Groq models).

The LLM is used by **every agent** (Intake, Classifier, PDF Analyst, Validator, User Confirmation, Publisher) through `AgentLoop`. It must support **tool calling** (function calling). Current setup: Groq `openai/gpt-oss-120b` – text only, so "Model can read images" must be **off**; image tools (`view_page`, `zoom_map_region`) are then not offered.

**Without the LLM documents stop** (by decision): an agent raises `AgentLlmError`, the document is retried, and after 3 attempts shows FAILED (Reprocess when the AI is back). Mail stays unread and folder files stay in place until the LLM is available.

**LLM call log**: table `llm_call_log` – one row per request: agent, document, order, run, turn, model, tools offered, full request (images replaced by a note), response, tools chosen, tokens, duration, status/error. Example: `SELECT agent, turn, tool_calls, total_tokens, duration_ms FROM llm_call_log ORDER BY id DESC;`

**Performance (measured with Groq gpt-oss-120b)**: about 0.5–12 s per LLM request; roughly 3 requests per Intake/Classifier/User Confirmation run, 4 for the Validator and 4–8 for the PDF Analyst – so about 1–3 minutes per document end to end.

**Learning:** when a reviewer marks an answer Incorrect, the comment, correct answer and page go to `agent_feedback`. The vision agent reads the most recent ones (`feedback_examples`, default 8) as examples in its prompt. Reviewer details also go to audit.

---

## 8. Validation rules (Validator agent)

File `backend/app/agents/validator.py`. Each rule is a class; settings in `app_settings.validation_rules` (Admin → Validation).

| Rule | Severity | Checks |
|---|---|---|
| ClassificationConfidence | WARNING | Type confidence below `min_classification_confidence` (0.6). |
| OrderNumberPresent | ERROR | Document has no order number (assign it from the Dashboard). |
| RequiredFields | ERROR | Plans (Gas/Electric/Water) must have Date Requested, Asset owner, Scheme/Reference (each switchable). |
| NewAssetOwner | INFO | A new asset owner was added to the meta table. |
| SchemeMatchesOrder | ERROR | Printed Scheme/Reference must equal the order number (email and manual uploads). |
| PlanAge | WARNING | Plan requested more than `max_plan_age_days` (28) ago. |
| OwnerListedInLsbud | INFO | Plan's owner is not in the order's LSBUD affected-members list. |
| MapPagePresent | ERROR | Gas/Electric document has no map page. |
| QuestionConfidence | WARNING (ERROR if confirmation is not required) | Any answer Unknown or below `min_question_confidence` (0.7). |

Result: any ERROR → `validation_status = FAILED`; else any WARNING → `WARNING`; else `PASSED`.

Next states: no questions → confirmation `NOT_REQUIRED`; all questions decided → `CONFIRMED`; otherwise `PENDING` when `upload_settings.require_confirmation` is true. Upload status becomes `READY` unless validation FAILED or confirmation is pending.

---

## 9. Status values

| Field | Values |
|---|---|
| `pipeline_stage` | RECEIVED → CLASSIFIED → ANALYZED → DONE, or FAILED (after 3 failed attempts) |
| `ocr_status` | PENDING, PROCESSING, COMPLETED, NOT_REQUIRED |
| `validation_status` | PENDING, PASSED, WARNING, FAILED |
| `confirmation_status` | PENDING, CONFIRMED, NOT_REQUIRED |
| `upload_status` | NOT_READY, READY, QUEUED, UPLOADING, UPLOADED, FAILED |
| `source_type` | EMAIL, FOLDER, MANUAL |
| Intake `outcome` | ACCEPTED, REJECTED, DUPLICATE, IGNORED |
| Question `scan_answer` | Yes, No, Unknown; `user_decision` CORRECT / INCORRECT; `final_answer` Yes / No |

---

## 10. Screens (UI) – file, API and stored procedures

Frontend files are in `frontend/src`. API routers in `backend/app/api/routers`. Repository wrapper: `backend/app/repositories/stores.py`. Procedures: `backend/db/002_procedures.sql`.

| Screen (menu) | Page file | Main API | Main stored procedures | Notes |
|---|---|---|---|---|
| Login | `pages/Login.jsx`, `auth.jsx` | `POST /api/auth/login`, `GET /api/auth/me`, `POST /api/auth/change-password` | `sp_user_get_by_email`, `sp_user_permissions`, `sp_user_touch_login`, `sp_user_set_password` | JWT valid 8 hours (`JWT_EXPIRE_MINUTES` 480). First login forces password change. |
| Dashboard | `pages/Dashboard.jsx`, `components/AssignOrder.jsx` | `/api/dashboard/summary`, `/api/dashboard/documents`, `POST /api/documents/{id}/assign` | `sp_dashboard_counts`, `sp_dashboard_grid`, `sp_document_assign_order`, `sp_user_assignable` | Stat cards, document grid with search/type filter, "Needs Order Number" filter + **Assign** (preview PDF or email). Refresh button; auto-refresh 15 s. |
| Prints – Manual Feed | `pages/ManualUpload.jsx` | `/api/manual-uploads` (GET list, POST upload, DELETE), `/api/manual-uploads/summary` | `sp_manual_upload_list`, `sp_manual_upload_summary`, `sp_manual_document_delete`, `sp_document_create` | Order number + drag & drop PDFs → **Submit for Validation**. Printed-order-number check, duplicate check. "Uploaded by" can be changed only by Administrator/Super User. Delete allowed after agents finish and before upload. Services: `backend/app/services/manual_upload.py`, `order_number.py`. Permission `orders.manual_upload`. |
| Live Monitor | `pages/Monitor.jsx` | `GET /api/monitor` (polled every 2 s; `doc_page`, `doc_search`) | `sp_monitor_counts`, `sp_monitor_agents`, `sp_monitor_latest`, `sp_monitor_document_page`, `sp_monitor_feed`, `sp_monitor_worker_age` | Pipeline strip, each agent's live action and MCP tool, documents list (filter by order no, paging 10), execution trace per document, activity log. |
| Safe Dig Validation (order list) | `pages/Orders.jsx` | `GET /api/orders`, `POST /api/orders/{no}/upload` | `sp_order_list`, `sp_upload_queue` | Per order: counts by type, overall status, **Approve for Upload**. Refresh button. |
| Order page (questionnaire) | `pages/OrderDetail.jsx`, `components/PdfViewer.jsx`, `components/EmailContent.jsx` | `GET /api/orders/{no}`, `/api/documents/{id}/pages`, `/pages/{n}`, `/file`, `/email`, `/questions/{key}/confirm`, `/questions/confirm-all`, `PUT /fields`, `POST /reprocess`, `POST /upload` | `sp_order_get`, `sp_order_documents`, `sp_document_questions_list`, `sp_document_question_confirm`, `sp_document_update_fields`, `sp_document_reset`, `sp_job_lsbud_owner_list`, `sp_order_validation_issues`, `sp_order_agent_runs`, `sp_upload_log_list` | Order information + LSBUD owners, documents table, **Validation Questionnaire** with page viewer (pages rendered as images), **Open PDF in new tab**, Correct / Incorrect (correct answer, page number, detailed comment), **Correct All**, HTP Team Required, **Approve for Upload (n)**, tabs: agent activity, validation issues, upload history. |
| Admin → Users & Roles | `pages/admin/Users.jsx` | `/api/admin/users`, `/roles`, `/roles/{id}/permissions` | `sp_user_list`, `sp_user_create`, `sp_user_update`, `sp_role_list`, `sp_permission_list`, `sp_role_set_permissions` | Create users, generate/reset passwords, change role permissions. |
| Admin → Email & Paths | `pages/admin/Intake.jsx`, `RulesEditor.jsx` | `/api/admin/mailboxes`, `/folders`, `/settings/intake_rules`, `/test` endpoints | `sp_mailbox_*`, `sp_folder_*`, `sp_setting_get/set` | Mailboxes (IMAP/Graph), folders (local/UNC), poll interval, owner user, intake rules (subject pattern, spam rules, size, file-name pattern). |
| Admin → Validation | `pages/admin/Validation.jsx` | `/api/admin/questions`, `/settings/validation_rules`, `/settings/classifier_rules`, `/settings/scan_profile` | `sp_question_def_*`, `sp_setting_*` | Questions per type (add/disable/delete), validation rule switches, classifier keywords, map scan colours. |
| Admin → AI Settings | `pages/admin/AiSettings.jsx` | `/api/admin/ai`, `/ai/test` | `sp_setting_*`, `sp_secret_get/set` | Provider, endpoint, model, key, image toggle, limits. |
| Admin → Integration | `pages/admin/Integration.jsx` | `/api/admin/integration`, `/test-endpoint`, `/test-receiver` | `sp_integration_get/save` | Client API URL, auth (None/Bearer/API key/Basic), Base64 or PATH, receiver folder, timeout, retries, upload mode (Approve button vs automatic). |
| Admin → Asset Owners | `pages/admin/AssetOwners.jsx` | `/api/admin/asset-owners/{type}` | `sp_asset_owner_list/save` | Known owners and aliases per type. |
| Admin → Logs | `pages/admin/Logs.jsx` | `/api/admin/logs/intake`, `/uploads`, `/audit` | `sp_intake_event_list`, `sp_upload_log_list`, `sp_audit_list` | Intake log (Safe Dig mail only), upload log, audit log. |

Layout/menu: `components/Layout.jsx`. Routes: `App.jsx`. API client: `api.js`. Shared UI (badges, pagination, refresh button, modals): `components/ui.jsx`. Styles: `styles.css`.

---

## 11. Client upload (Publisher JSON)

One HTTP POST per order to `client_integration.endpoint_url`:

```json
{
  "messageId": "uuid", "generatedAt": "ISO time", "uploadFormat": "BASE64 | PATH", "orderNo": "5003659058",
  "order": { "lsbudReference": "...", "startDate": "...", "endDate": "...", "dateOfEnquiry": "...", "siteLocation": "..." },
  "lsbudAssetOwners": [ { "assetOwner": "...", "assetType": "...", "phoneEmail": "...", "emergencyOnly": "...", "status": "..." } ],
  "documents": [ {
      "documentId": "uuid", "documentType": "GAS", "documentName": "...", "fileName": "5003659058_GAS_ab12cd34.pdf",
      "storageFolder": "2026/11/20/5003659058", "sha256": "...", "pageCount": 4, "assetOwner": "Cadent",
      "dateRequested": "2026-11-18", "schemeReference": "5003659058", "htpTeamRequired": true,
      "questions": [ { "key": "gas_high_pressure_amber", "question": "...", "answer": "Yes", "scannedAnswer": "Yes", "userConfirmed": true } ],
      "fileBase64": "...  (BASE64 mode)", "filePath": "... (PATH mode)"
  } ]
}
```

Retries: `client_integration.max_retries` (3), timeout `timeout_seconds` (60). Each attempt result goes to `upload_logs` (HTTP status, response, attempts, who triggered).

---

## 12. Database tables

Schema file `backend/db/001_schema.sql`. All access via stored procedures in `002_procedures.sql`. Reference data in `003_seed.sql`. Migration: `python scripts/migrate.py` (idempotent, safe to re-run).

**Identity and configuration**

| Table | Purpose | Key columns |
|---|---|---|
| `roles` | Roles: ADMIN (Administrator), SUPER_USER, SAFEDIG_USER | code, name, is_system |
| `permissions` | Permission codes (section 13) | code, category, description |
| `role_permissions` | Which role has which permission | role_id, permission_code |
| `users` | Application users | user_code (UserId in folder file names), full_name, email, password_hash (bcrypt), role_id, is_active, must_change_password |
| `app_settings` | Admin-editable JSON settings: `upload_settings`, `intake_rules`, `classifier_rules`, `validation_rules`, `ai_settings`, `scan_profile` | key, value (jsonb) |
| `app_secrets` | Encrypted secrets (e.g. AI API key) | name, ciphertext (Fernet) |
| `mailboxes` | Monitored mailboxes | provider IMAP/GRAPH, email_address, host/port/ssl, tenant/client id, mail_folder, secret_ciphertext, assigned_user_id, poll_seconds, last_status |
| `intake_folders` | Monitored folders (local or UNC) | path, username, secret_ciphertext, post_action MOVE/KEEP, poll_seconds |
| `client_integration` | Single row: client API and receiver settings | upload_format, endpoint_url, auth_type, timeout_seconds, max_retries, receiver_path |

**Reference / learning data**

| Table | Purpose |
|---|---|
| `meta_asset_owner_lsbud`, `meta_asset_owner_gas`, `meta_asset_owner_electric`, `meta_asset_owner_water` | Known asset owners per type, with aliases. Agents add new owners automatically (source AGENT). |
| `question_definitions` | The questionnaire per document type: question text, guidance for AI, scanner signals, needs_vision, triggers_htp, order, active. |
| `agent_feedback` | Reviewer corrections (wrong answer, correct answer, comment, page). Used as AI prompt memory. |

**Operational data**

| Table | Purpose | Key columns |
|---|---|---|
| `orders` | One row per order number, filled from LSBUD | order_no, lsbud_ref, start_date, end_date, date_of_enquiry, site_location |
| `documents` | Central table: one row per received PDF and its whole state | order_no, owner_user_id, source_type, sender/receiver, original_name, temp_path, sha256, page_count, doc_type, classification_confidence/method, asset_owner, date_requested, scheme_ref, htp_required, extracted (jsonb), page_map, the five status fields, attempts, last_error, order_assigned. Unique (sha256, order_no) stops duplicates. |
| `email_messages` | The original email behind emailed documents (subject, sender, recipients, body, attachment names) | source_id, message_ref |
| `job_lsbud_asset_owner` | The LSBUD "affected members" table per order | order_no, asset_owner, asset_type, phone_email, emergency_only, status |
| `document_questions` | Questionnaire answers per document | scan_answer, confidence, source (SCAN/AI/SCAN+AI), reason, evidence (pages, boxes), user_decision, final_answer, user_comment, location_page, confirmed_by/at |
| `validation_issues` | Validator findings per document | rule, severity ERROR/WARNING/INFO, message |
| `agent_runs` | Every agent run: live action, MCP tool, tool-call count, AI tokens, summary, timings | document_id, agent, status, action, tool, tool_calls, llm_tokens |
| `intake_events` | Intake log: what arrived and why it was accepted/rejected | source, message_ref, file_name, sender, subject, outcome, reason |
| `intake_read_mail` | Mail already read (kept after a demo reset so it is not read again) | source_id, message_ref |
| `upload_logs` | Every upload attempt to the client | order_no, document_ids, upload_format, status, http_status, attempts, response, triggered_by |
| `audit_log` | Who did what: logins, confirmations, Correct All, uploads, manual uploads, deletions, setting changes | user_id, action, entity, detail |
| `llm_call_log` | Every LLM request and response, per agent (agentic redesign) | agent, document_id, order_no, run_id, turn, model, tools_offered, request, response, tool_calls, tokens, duration_ms, status, error |

**Stored procedure groups** (all `sp_*` in `002_procedures.sql`): users/roles (`sp_user_*`, `sp_role_*`, `sp_permission_list`), settings/secrets (`sp_setting_*`, `sp_secret_*`), intake (`sp_mailbox_*`, `sp_folder_*`, `sp_intake_*`, `sp_email_message_save`), documents/pipeline (`sp_document_create`, `sp_document_claim`, `sp_document_advance`, `sp_document_release_with_error`, `sp_document_set_classification`, `sp_document_set_analysis`, `sp_document_set_ocr_status`, `sp_document_set_order`, `sp_document_set_path`, `sp_document_reset`, `sp_document_delete`, `sp_document_is_duplicate`, `sp_document_recompute_htp`), questions (`sp_document_questions_*`, `sp_document_question_confirm`, `sp_question_def_*`), validation (`sp_validation_replace`, `sp_validation_list`), orders (`sp_order_*`, `sp_job_lsbud_owner_*`), dashboard (`sp_dashboard_counts`, `sp_dashboard_grid`), monitor (`sp_monitor_*`), uploads (`sp_upload_queue`, `sp_upload_queue_all_ready`, `sp_upload_claim_next`, `sp_upload_mark`, `sp_upload_log_*`, `sp_integration_*`), knowledge (`sp_asset_owner_*`, `sp_feedback_recent`), agent runs (`sp_agent_run_*`), manual upload (`sp_manual_upload_list`, `sp_manual_upload_summary`, `sp_manual_document_delete`), audit (`sp_audit_add`, `sp_audit_list`).

---

## 13. Roles and permissions

| Permission | Meaning | Admin | Super User | SafeDig User |
|---|---|---|---|---|
| orders.view_own | See own orders | ✔ | ✔ | ✔ |
| orders.view_all | See every order | ✔ | ✔ | |
| orders.confirm | Confirm/correct answers, assign order numbers, edit fields | ✔ | ✔ | |
| orders.upload | Approve for Upload | ✔ | ✔ | |
| orders.reprocess | Send a document back through the agents | ✔ | ✔ | |
| orders.manual_upload | Prints – Manual Feed screen | ✔ | ✔ | ✔ |
| admin.users / intake / validation / integration / ai / meta / logs | Admin screens | ✔ | | |

Role permissions can be changed in Admin → Users & Roles. A user without `orders.view_all` only sees documents they own (owner chosen from mailbox/recipient e-mail, folder file-name UserId, LSBUD enquirer e-mail, or the manual uploader).

---

## 14. Security

- Passwords: bcrypt (12 rounds, SHA-256 pre-hash). Forced change on first login. Generated passwords for new users.
- Sessions: JWT (HS256), 8 hours, secret `JWT_SECRET` in `backend/.env`.
- Secrets (mailbox passwords, AI key, client API key, share passwords) encrypted with Fernet using `APP_MASTER_KEY`; never returned to the browser.
- Every API call checks the permission (`require(...)` in `backend/app/api/deps.py`); documents outside the user's scope answer 404.
- Mail is opened read-only; attachments go to quarantine first; PDFs are validated before use; file names are sanitised.
- All database access through stored procedures with parameters (no SQL built from user input).
- Audit log of user actions.
- Configuration: `backend/.env` (DATABASE_URL, APP_MASTER_KEY, JWT_SECRET, STORAGE_ROOT, CORS_ORIGINS, WORKER_CONCURRENCY, MAX_STAGE_ATTEMPTS, STAGE_LOCK_MINUTES), created by `scripts/setup_env.py`.

---

## 15. Storage layout

`backend/storage/` (configurable `STORAGE_ROOT`):
- `quarantine/` – files just received, before checks.
- `documents/YYYY/MM/DD/<OrderNo>/` – accepted PDFs (date = received date). `NoOrder` until the order number is known; then the file is moved.
- `outbox/` – temporary JSON payloads while publishing (deleted after sending).
- In PATH mode the same `YYYY/MM/DD/OrderNo` layout is used on the client's receiver folder.

---

## 16. Failure handling

- Agent error → run logged FAILED with the error; document released and retried; after 3 attempts `pipeline_stage = FAILED` and the reason is shown (Dashboard "Failed / Exceptions", Live Monitor trace, order page).
- Validation errors → `validation_status = FAILED`, upload blocked, issues listed on the order page.
- Upload error → `upload_status = FAILED`, response kept in `upload_logs`; the user can approve again (retry).
- Mailbox/folder error → `last_status = ERROR` with message on Email & Paths.
- AI unavailable or invalid answer → the agent fails, the document is retried and after 3 attempts marked FAILED (by design, no rule fallback); every failed LLM request is in `llm_call_log` with its error.
- Users can **Reprocess** a document, **correct extracted details** (revalidates), **assign** a missing order number, or on Manual Feed **delete** a failed upload and upload the right file.
- There is currently **no e-mail notification** on failure; failures are shown in the UI and logs.

---

## 17. Setup and deployment (summary)

1. PostgreSQL 14+; create database `safedig_agent`.
2. `cd backend`, `python -m venv .venv`, `.venv\Scripts\pip install -r requirements.txt` (Python 3.11/3.12). For Python 3.13/3.14 use `requirements-py314.txt` plus `pip install rapidocr-onnxruntime==1.4.4 --no-deps --ignore-requires-python`.
3. `python scripts/setup_env.py` (creates `.env` with keys), `python scripts/migrate.py` (tables, procedures, seed).
4. `cd frontend`, `npm install`, `npm run build` (creates `frontend/dist`, served by the API).
5. Run the API (`--host 0.0.0.0` so other PCs can open `http://<server-ip>:8010`), the worker, and optionally the demo client.
6. Log in as admin, change password, configure Email & Paths, Integration, AI Settings.

After frontend changes run `npm run build` again; after backend changes restart the API and worker; after SQL changes run `scripts/migrate.py`.

Tests: `backend/tests` (pytest) – manual upload, LLM gateway, rules, scanner, storage layout, mail subject filter, activity.

---

## 18. Likely manager questions – short answers

- **Is this real AI or just rules?** Fully agentic: every agent gives the LLM its own prompt and only its own MCP tools; the LLM decides which tools to call, in which order, and the final answer. Rules, OCR and the colour scanner still exist, but as MCP tools the LLM calls. The orchestrator (plain code) only controls the workflow.
- **Which AI model?** Configurable: any OpenAI-compatible model with tool calling (Azure OpenAI GPT-4o, Groq gpt-oss-120b, OpenRouter…). Changed in Admin → AI Settings, no code change.
- **What if the AI is down or wrong?** Down: documents stop and are retried (shown FAILED after 3 attempts). Wrong: safety guards – the LLM can add findings but never remove a rule error or a detected pipe; a human confirms before upload; every request/response is in `llm_call_log` for audit.
- **Where are the prompts?** `backend/app/prompts/*.md`, one per agent plus the orchestrator, loaded and logged when the worker starts.
- **How accurate is it?** Every answer carries a confidence and a reason (which page, which colour/symbol). Uncertain answers (< 70 %) are flagged for review. The policy is "any positive finding = Yes" to avoid missing an asset.
- **What is MCP?** Model Context Protocol – a standard way to expose tools to AI agents. Each capability is its own tool server, so tools are reusable, testable and isolated; the Live Monitor shows which tool each agent is using.
- **Can it scale?** Yes: state is in PostgreSQL, documents are claimed with row locks, `WORKER_CONCURRENCY` controls parallelism, more workers can run.
- **Where is the data?** On-premises PostgreSQL and local storage; OCR runs offline; only AI calls (if enabled) leave the network, and only the needed page/text.
- **How is it audited?** `agent_runs` (every agent step with tools and tokens), `intake_events`, `validation_issues`, `upload_logs`, `audit_log`.
- **How do we add a new document type or question?** Questions: Admin → Validation (no code). New type: add an extractor class in `analysis/extractors.py` and keywords in classifier rules.
- **What does HTP Team Required mean?** Set to Yes when any HTP-triggering question (high-pressure gas, HV electric, warning box, private networks) is answered Yes; sent to the client as `htpTeamRequired`.
- **Why are some emails rejected?** Subject doesn't match (now not even fetched), no attachment, blocked/not-allowed sender domain, spam flag, SPF/DKIM/DMARC fail, blocked keyword, or the AI spam check. The reason is in Admin → Logs → Intake.
- **How long does a document take?** Seconds for text PDFs; longer for scanned multi-page plans (OCR) and when AI vision is used. The Live Monitor shows timings per step.
- **What does a reviewer still have to do?** Confirm or correct the questionnaire answers (or Correct All) and click Approve for Upload (unless AUTO mode).
