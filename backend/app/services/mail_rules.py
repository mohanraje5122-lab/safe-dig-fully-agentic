"""Configured mail screening rules (Admin > Email & Paths > Rules).

Pure logic, run by the ``check_message_rules`` MCP tool (mailbox server). The Intake agent's
LLM reads the result, and a failed check is always final ("the LLM can add, not remove").
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class Screening:
    accepted: bool
    outcome: str   # ACCEPTED, IGNORED or REJECTED (intake log outcome)
    reason: str


def _domain(address: str) -> str:
    return address.rsplit("@", 1)[-1].lower() if "@" in address else ""


class MailScreen:
    """Decides whether a message may be processed at all."""

    def __init__(self, rules: dict):
        self.rules = rules

    def relevant(self, message: dict) -> Screening:
        if not re.search(self.rules["subject_regex"], message["subject"], re.I):
            return Screening(False, "IGNORED", "Subject does not match the configured Safe Dig pattern.")
        for pattern in self.rules.get("body_required_regex", []):
            if not re.search(pattern, message["body"], re.I | re.S):
                return Screening(False, "IGNORED", f"Body does not match required pattern: {pattern}")
        if not message["attachments"]:
            return Screening(False, "IGNORED", "No attachments.")
        return Screening(True, "ACCEPTED", "")

    def spam(self, message: dict) -> Screening:
        domain = _domain(message["sender"])
        allowed = [d.lower() for d in self.rules.get("allowed_sender_domains", [])]
        if domain in [d.lower() for d in self.rules.get("blocked_sender_domains", [])]:
            return Screening(False, "REJECTED", f"Sender domain {domain} is blocked.")
        if allowed and domain not in allowed:
            return Screening(False, "REJECTED", f"Sender domain {domain} is not on the allowed list.")
        if message.get("spam_flag", "").strip().upper() == "YES":
            return Screening(False, "REJECTED", "Mail server flagged this message as spam.")
        if self.rules.get("reject_failed_authentication", True) and re.search(r"\b(dmarc|spf|dkim)=fail\b", message.get("auth_results", ""), re.I):
            return Screening(False, "REJECTED", "Sender authentication (SPF, DKIM or DMARC) failed.")
        text = f"{message['subject']} {message['body']}".lower()
        hit = next((k for k in self.rules.get("blocked_keywords", []) if k.lower() in text), None)
        if hit:
            return Screening(False, "REJECTED", f"Contains blocked phrase: {hit}")
        return Screening(True, "ACCEPTED", "")

    def check(self, message: dict) -> Screening:
        """Relevance first, then the spam rules."""
        verdict = self.relevant(message)
        return self.spam(message) if verdict.accepted else verdict
