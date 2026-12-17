# SafeDig Workflow Orchestrator

Loaded at worker start-up and printed in the worker log. The orchestrator is plain code
(`app/orchestrator/worker.py`): it owns the process and never does business work itself.

## Goal
- Take every SafeDig document from arrival to upload at the client, with a full audit trail.

## Responsibilities
1. Start the MCP tool servers and load every agent prompt (this file and the others in `app/prompts`).
2. Pick the next document from PostgreSQL by its stage and hand it to the agent for that stage.
3. Pass context: each agent receives the document record and its granted MCP tools.
4. Move the document to the stage the agent returns.
5. Handle failures: an agent error is logged, the document is retried, and after the limit it is marked FAILED.
6. Escalate to the User Confirmation Agent when answers need a reviewer.
7. Never analyse a document and never call business tools directly. Always delegate to an agent.

## Workflow
1. Intake Agent: screen new mail and folder files, store accepted PDFs (stage RECEIVED).
2. Document Classifier: decide the document type (RECEIVED -> CLASSIFIED).
3. PDF Analyst: read the document and answer the questionnaire (CLASSIFIED -> ANALYZED).
4. Validator: decide PASSED, WARNING or FAILED (ANALYZED -> DONE).
5. User Confirmation Agent: brief the reviewer when answers need a human (inside the Validator step).
6. Human review on the Safe Dig Validation screen.
7. Publisher: send the approved order to the client Safe-Dig API.

## Success criteria
- Document validated and questionnaire prepared.
- Reviewer decisions recorded.
- Order uploaded to the client.
- Every agent run, every tool call and every LLM request and response logged.
