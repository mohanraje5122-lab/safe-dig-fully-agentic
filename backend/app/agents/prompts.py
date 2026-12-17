"""Agent prompts, kept as Markdown files in ``app/prompts`` (one file per agent).

The worker calls :func:`load_prompts` once at start-up, so a missing or empty prompt
stops the worker immediately instead of failing later on a document. Agents then
read their prompt with :func:`prompt` by file name, e.g. ``prompt("classifier_agent")``.
"""
from __future__ import annotations

import logging
from functools import lru_cache
from pathlib import Path

log = logging.getLogger(__name__)

PROMPT_DIR = Path(__file__).resolve().parent.parent / "prompts"

# Every prompt the application needs: file name (without .md) -> who uses it.
REQUIRED_PROMPTS = {
    "orchestrator": "Workflow Orchestrator (worker.py)",
    "intake_agent": "Intake Agent (agents/intake.py)",
    "classifier_agent": "Document Classifier (agents/classifier.py)",
    "pdf_analyst_agent": "PDF Analyst (agents/analyst.py)",
    "validator_agent": "Validator (agents/validator.py)",
    "user_confirmation_agent": "User Confirmation Agent (agents/user_confirmation.py)",
    "publisher_agent": "Publisher (agents/publisher.py)",
}


@lru_cache
def prompt(name: str) -> str:
    """The text of one prompt file. Read from disk once, then cached."""
    path = PROMPT_DIR / f"{name}.md"
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"Prompt file {path} is empty.")
    return text


def load_prompts() -> dict[str, str]:
    """Load and check every prompt at start-up, and log what each agent was told to do."""
    loaded = {}
    for name, user in REQUIRED_PROMPTS.items():
        loaded[name] = prompt(name)
        title = loaded[name].splitlines()[0].lstrip("# ").strip()
        log.info("Prompt loaded: %-24s %-28s used by %s", f"{name}.md", f"({title})", user)
    return loaded
