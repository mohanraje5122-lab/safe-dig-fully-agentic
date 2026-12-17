"""Intake Agent: decides with the LLM whether new mail and folder files enter SafeDig.

Flow for one email (``_handle_message``)
1. The orchestrator's intake loop fetched the mail (MCP ``fetch_new_messages``; only Safe Dig subjects).
2. The LLM gets the prompt ``prompts/intake_agent.md``, the email and two tools:
   ``check_message_rules`` (configured spam/sender rules) and ``check_attachment`` (file checks).
3. The LLM decides ACCEPT or REJECT per email and per file.
4. Safety guard: a failed rule check always rejects, whatever the LLM said.
5. Accepted files are stored (MCP ``promote_to_store``) and become documents at stage RECEIVED.

Folder files follow the same pattern with ``parse_folder_file_name`` instead of the mail rules.
If the LLM is unavailable nothing is stored: the mail stays unread and the file stays in its
folder, so both are picked up again on the next poll.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from app.agents.activity import progress_reporter
from app.agents.agent_loop import AgentLoop, LlmRateLimited, LoopResult, ToolGrant, computed
from app.agents.base import AgentContext, SubRun
from app.agents.prompts import prompt
from app.services.mail_rules import MailScreen  # noqa: F401  (re-exported for the tests)

log = logging.getLogger(__name__)
BODY_CHARS_FOR_MODEL = 3000


class IntakeAgent:
    name = "Intake Agent"

    def __init__(self, context: AgentContext):
        self.context = context
        self.repos = context.repos
        self.tools = context.tools

    @contextmanager
    def _check(self) -> Iterator[SubRun]:
        """Show a mailbox or folder check as live. It is only kept if it found something."""
        run_id = self.repos.runs.start(None, self.name)
        calls, tokens = self.tools.calls, self.context.tokens_used
        self.tools.watcher = progress_reporter(self.repos, [run_id])
        self.context.run_id = run_id
        run = SubRun()
        try:
            yield run
        finally:
            self.tools.watcher, self.context.run_id = None, None
            if run.summary:
                self.repos.runs.finish(run_id, run.status, run.summary, {}, self.tools.calls - calls, self.context.tokens_used - tokens)
            else:
                self.repos.runs.discard(run_id)

    # ------------------------------------------------------------------- email
    def poll_mailbox(self, mailbox: dict) -> None:
        mailbox_id = str(mailbox["id"])
        try:
            with self._check() as check:
                rules = self.repos.settings.get("intake_rules")
                # Only mail with the Safe Dig subject is fetched. Other mail is left alone and not logged.
                messages = self.tools.call("mailbox", "fetch_new_messages", mailbox_id=mailbox_id, subject_regex=rules["subject_regex"])["messages"]
                for message in messages:
                    self._handle_message(mailbox, message)
                if messages:
                    check.summary = f"Mailbox {mailbox['name']}: {len(messages)} new message(s) screened by the AI model."
            self.repos.intake.mailbox_status(mailbox_id, f"OK: {len(messages)} new message(s)")
        except Exception as exc:
            log.exception("Mailbox %s failed", mailbox["name"])
            self.repos.intake.mailbox_status(mailbox_id, "ERROR", str(exc)[:1000])
            if isinstance(exc, LlmRateLimited):
                raise  # the orchestrator pauses all agents until the provider allows requests again

    def _handle_message(self, mailbox: dict, message: dict) -> None:
        common = {"source_type": "EMAIL", "source_id": str(mailbox["id"]), "source_name": mailbox["name"], "message_ref": message["ref"],
                  "sender": message["sender"], "subject": message["subject"][:500]}
        paths = {a["name"]: a["path"] for a in message["attachments"]}
        rule_arguments = {"sender": message["sender"], "subject": message["subject"], "body": message["body"], "auth_results": message["auth_results"],
                          "spam_flag": message["spam_flag"], "attachment_names": list(paths)}

        # 1. Hard checks first, through the same MCP tools. A failed rule or file check is final
        #    whatever the LLM would say, so in those cases the LLM is not asked (no wasted tokens).
        rules = self.tools.call("mailbox", "check_message_rules", **rule_arguments)
        if not rules["passed"]:
            self._reject(common, None, rules["outcome"], rules["reason"], paths.values())
            return
        checks = {name: self.tools.call("storage", "check_attachment", path=path, file_name=name, order_no=None) for name, path in paths.items()}
        if not any(check["accepted"] for check in checks.values()):
            for name, path in paths.items():
                self._reject(common, name, checks[name]["outcome"], checks[name]["reason"], [path])
            return

        # 2. Ask the LLM. Paths and the full message are bound, so the model only names files.
        task = {"source": "EMAIL", "mailbox": mailbox["name"], "sender": message["sender"], "subject": message["subject"], "sent_at": message["sent_at"],
                "body": message["body"][:BODY_CHARS_FOR_MODEL], "attachments": [{"file_name": a["name"], "size_kb": a["size"] // 1024} for a in message["attachments"]]}
        grants = [ToolGrant("check_message_rules", rule_arguments), ToolGrant("check_attachment", self._bind_file(paths, order_no=None))]
        try:
            outcome = AgentLoop(self.context, self.name, prompt("intake_agent"), source_type="EMAIL", source_label=message["subject"]).run(
                task, grants, ["decision", "reason", "attachments"], required_tools=["check_message_rules", "check_attachment"])
        except Exception:
            self._discard(paths.values())  # nothing stored: the mail is fetched again on the next poll
            raise

        # 3. The LLM may add a rejection, never remove one (the rules already passed above).
        if str(outcome.answer["decision"]).upper() != "ACCEPT":
            self._reject(common, None, "REJECTED", f"AI intake check: {outcome.answer['reason']}", paths.values())
            return

        # 4. Store the accepted files.
        self.repos.intake.save_email(
            source_id=common["source_id"], message_ref=message["ref"], subject=message["subject"], sender=message["sender"], recipients=message["recipients"],
            sent_at=message["sent_at"], body=message["body"], attachment_names=list(paths),
        )
        decisions = {str(a.get("file_name")): a for a in outcome.answer.get("attachments", []) if isinstance(a, dict)}
        owner, receiver = self._owner_for_mail(mailbox, message), self._receiver(mailbox, message)
        for name, path in paths.items():
            # Each attachment stands alone. Its order number is read later from its own PDF (Scheme/Reference).
            self._decide_file(checks[name], decisions.get(name), name, path, common, order_no=None, owner=owner, sender=message["sender"],
                              receiver=receiver, document_name=Path(name).stem, source_ref=message["ref"])

    # ----------------------------------------------------------------- folders
    def poll_folder(self, folder: dict) -> None:
        folder_id = str(folder["id"])
        try:
            rules = self.repos.settings.get("intake_rules")
            with self._check() as check:
                files = self.tools.call("storage", "list_stable_files", folder_id=folder_id, stable_seconds=rules["folder_stable_seconds"])["files"]
                for file in files:
                    self._handle_file(folder, file)
                if files:
                    check.summary = f"Folder {folder['name']}: {len(files)} file(s) screened by the AI model."
            self.repos.intake.folder_status(folder_id, f"OK: {len(files)} file(s)")
        except Exception as exc:
            log.exception("Folder %s failed", folder["name"])
            self.repos.intake.folder_status(folder_id, "ERROR", str(exc)[:1000])
            if isinstance(exc, LlmRateLimited):
                raise  # the orchestrator pauses all agents until the provider allows requests again

    def _handle_file(self, folder: dict, file: dict) -> None:
        folder_id, name = str(folder["id"]), file["name"]
        common = {"source_type": "FOLDER", "source_id": folder_id, "source_name": folder["name"], "message_ref": f"{name}:{file['size']}",
                  "sender": "Folder intake", "subject": None}
        if folder["post_action"] == "KEEP" and self.repos.intake.message_seen(folder_id, common["message_ref"]):
            return

        # Hard checks first: a wrong file name or a failed file check is final, so the LLM is not asked.
        parsed = self.tools.call("storage", "parse_folder_file_name", file_name=name)
        if not parsed["matches"]:
            self._reject(common, name, "REJECTED", parsed["reason"], [])
            self.tools.call("storage", "finish_folder_file", folder_id=folder_id, name=name, accepted=False)
            return
        # A copy goes to quarantine; the original stays in the folder until the decision is made.
        staged = self.tools.call("storage", "stage_folder_file", folder_id=folder_id, name=name)["path"]
        check = self.tools.call("storage", "check_attachment", path=staged, file_name=name, order_no=parsed["order_no"])
        if not check["accepted"]:
            self._reject(common, name, check["outcome"], check["reason"], [staged])
            self.tools.call("storage", "finish_folder_file", folder_id=folder_id, name=name, accepted=False)
            return

        task = {"source": "FOLDER", "folder": folder["name"], "attachments": [{"file_name": name, "size_kb": file["size"] // 1024}]}

        @computed(hides=("path", "order_no"))
        def bind_file(arguments: dict, so_far: LoopResult) -> dict:
            parsed = so_far.last("parse_folder_file_name") or {}
            return {"path": staged, "file_name": name, "order_no": parsed.get("order_no")}

        grants = [ToolGrant("parse_folder_file_name", {"file_name": name}), ToolGrant("check_attachment", bind_file)]
        try:
            outcome = AgentLoop(self.context, self.name, prompt("intake_agent"), source_type="FOLDER", source_label=name).run(
                task, grants, ["decision", "reason"], required_tools=["parse_folder_file_name", "check_attachment"])
        except Exception:
            self._discard([staged])  # the original is still in the folder and is retried next poll
            raise

        decision = {"accept": str(outcome.answer["decision"]).upper() == "ACCEPT", "reason": outcome.answer["reason"]}
        accepted = self._decide_file(check, decision, name, staged, common, order_no=parsed["order_no"],
                                     owner=self.repos.users.find_owner(user_code=parsed["user_code"]), sender=f"Folder: {folder['name']}",
                                     receiver=parsed["user_code"], document_name=parsed["document_name"], source_ref=str(folder["path"]))
        self.tools.call("storage", "finish_folder_file", folder_id=folder_id, name=name, accepted=accepted)

    # ----------------------------------------------------------------- shared
    def _bind_file(self, paths: dict[str, str], order_no):
        @computed(hides=("path", "order_no"))
        def bind(arguments: dict, so_far: LoopResult) -> dict:
            name = arguments.get("file_name")
            if name not in paths:
                raise ValueError(f"Unknown file {name}. Use a file_name from the task.")
            return {"path": paths[name], "order_no": order_no}
        return bind

    def _decide_file(self, check: dict, decision: dict | None, name: str, path: str, common: dict, **document) -> bool:
        """Store one file if both the file checks (made before the LLM) and the LLM accept it."""
        if not check["accepted"]:
            return self._reject(common, name, check["outcome"], check["reason"], [path])
        if decision is not None and not decision.get("accept", True):
            return self._reject(common, name, "REJECTED", f"AI intake check: {decision.get('reason', 'not a SafeDig document')}", [path])
        self._store(path, name, check, common, **document)
        return True

    def _store(self, path, original_name, check, common, *, order_no, owner, sender, receiver, document_name, source_ref) -> None:
        stored = self.tools.call("storage", "promote_to_store", path=path, original_name=original_name, order_no=order_no)
        document_id = self.repos.documents.create(
            order_no=order_no, owner_user_id=owner, source_type=common["source_type"], source_id=common["source_id"], source_ref=source_ref,
            sender=sender, receiver=receiver, original_name=original_name, document_name=document_name, temp_path=stored["path"],
            sha256=check["sha256"], size_bytes=check["size_kb"] * 1024, page_count=check["pages"],
        )
        reason = f"Stored as document {document_id}." + ("" if owner else " No matching user: visible to administrators only.")
        self.repos.intake.add_event(file_name=original_name, outcome="ACCEPTED", reason=reason, **common)
        run_id = self.repos.runs.start(document_id, self.name)
        self.repos.runs.finish(run_id, "SUCCESS", f"Accepted from {common['source_type'].lower()} by the AI intake check: {check['pages']} page(s).", {"sha256": check["sha256"]})

    def _reject(self, common: dict, file_name, outcome: str, reason: str, paths) -> bool:
        self.repos.intake.add_event(file_name=file_name, outcome=outcome, reason=reason, **common)
        self._discard(paths)
        return False

    def _discard(self, paths) -> None:
        for path in paths:
            self.tools.call("storage", "discard_file", path=path)

    def _owner_for_mail(self, mailbox: dict, message: dict):
        for address in [str(mailbox["email_address"]), *message["recipients"]]:
            owner = self.repos.users.find_owner(email=address)
            if owner:
                return owner
        return mailbox["assigned_user_id"]

    @staticmethod
    def _receiver(mailbox: dict, message: dict) -> str:
        address = str(mailbox["email_address"]).lower()
        return next((r for r in message["recipients"] if r.lower() == address), address)
