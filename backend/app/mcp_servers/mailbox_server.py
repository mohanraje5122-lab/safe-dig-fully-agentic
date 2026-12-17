"""Mailbox MCP server: read mail and stage attachments."""
from __future__ import annotations

import uuid
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from app.mcp_servers.mail_providers import GraphProvider, ImapProvider, MailProvider, subject_filter
from app.mcp_servers.runtime import repos, storage_dir
from app.services.mail_rules import MailScreen

server = FastMCP("safedig-mailbox")
MAX_BODY_CHARS = 200_000


def _provider(mailbox: dict) -> MailProvider:
    secret = repos().box.decrypt(mailbox["secret_ciphertext"])
    if mailbox["provider"] == "GRAPH":
        return GraphProvider(mailbox["tenant_id"], mailbox["client_id"], secret, str(mailbox["email_address"]), mailbox["mail_folder"])
    return ImapProvider(mailbox["host"], mailbox["port"], mailbox["use_ssl"], mailbox["username"] or str(mailbox["email_address"]), secret, mailbox["mail_folder"])


def _load(mailbox_id: str) -> dict:
    mailbox = repos().intake.mailbox(mailbox_id)
    if mailbox is None:
        raise ValueError("Mailbox not found")
    return mailbox


# Not an MCP tool: the Admin "Test" button calls it directly. Agents never need it.
def test_mailbox(mailbox_id: str) -> dict:
    """Check that a configured mailbox can be opened."""
    return {"message": _provider(_load(mailbox_id)).test()}


@server.tool()
def check_message_rules(sender: str, subject: str, body: str, auth_results: str, spam_flag: str, attachment_names: list[str]) -> dict:
    """Run the configured mail rules on one email: subject and body patterns, attachments present,
    blocked or allowed sender domains, the mail server's spam flag, SPF/DKIM/DMARC results and blocked phrases.
    passed=false means the email must be rejected."""
    message = {"sender": sender, "subject": subject, "body": body, "auth_results": auth_results, "spam_flag": spam_flag, "attachments": attachment_names}
    verdict = MailScreen(repos().settings.get("intake_rules")).check(message)
    return {"passed": verdict.accepted, "outcome": verdict.outcome, "reason": verdict.reason or "All configured mail rules passed."}


@server.tool()
def fetch_new_messages(mailbox_id: str, limit: int = 25, subject_regex: str | None = None) -> dict:
    """Fetch unseen messages whose subject matches ``subject_regex``. Other mail is not downloaded.

    Attachments are written to quarantine and returned as paths.
    """
    mailbox = _load(mailbox_id)
    intake = repos().intake
    messages = _provider(mailbox).fetch_recent(limit, lambda ref: intake.message_seen(mailbox_id, ref), subject_filter(subject_regex))
    quarantine = storage_dir("quarantine")
    output = []
    for message in messages:
        attachments = []
        for attachment in message.attachments:
            target = quarantine / f"{uuid.uuid4().hex}{Path(attachment.name).suffix.lower()}"
            target.write_bytes(attachment.content)
            attachments.append({"name": attachment.name, "path": str(target), "size": len(attachment.content)})
        output.append({
            "ref": message.ref, "subject": message.subject, "sender": message.sender, "recipients": message.recipients,
            "body": message.body[:MAX_BODY_CHARS], "sent_at": message.sent_at, "auth_results": message.auth_results, "spam_flag": message.spam_flag, "attachments": attachments,
        })
    return {"messages": output}


if __name__ == "__main__":
    server.run()
