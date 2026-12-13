"""Hard-bounce processing from a dedicated bounce mailbox.

Live mails are sent with ``BOUNCE_EMAIL`` as the SMTP envelope sender
(Return-Path), so delivery-status notifications (DSNs) land in that mailbox and
never in the main inbox. This module reads only that mailbox over IMAPS:

- it looks only at unread messages and marks each one read after handling it;
- it acts only on standard DSNs (``multipart/report; report-type=delivery-status``)
  with ``Action: failed`` and a permanent ``5.x.x`` status;
- it suppresses a bounced address only if this system sent it a live mail;
- it stores no message bodies, only the suppression and an audit event.

Human replies to campaigns still go to the From/Reply-To mailbox, which this
code never opens, so opt-out replies remain an operator task.

Run once with ``python -m naturwell.bounces`` (systemd timer) or via
``POST /ops/bounces/process``.
"""
from __future__ import annotations

import email
import email.policy
import imaplib
import ssl
from email.message import Message
from typing import Any, Callable

from .config import Settings
from .logging import logger
from .repository import Repository

BOUNCE_SUPPRESSION_REASON = "hard_bounce"
MAX_MESSAGES_PER_RUN = 200


def _addr(value: str | None) -> str:
    """``rfc822; User@Example.de`` -> ``user@example.de``."""
    if not value:
        return ""
    raw = value.split(";", 1)[1] if ";" in value else value
    return raw.strip().strip("<>").strip().lower()


def parse_hard_bounces(raw_message: bytes) -> list[str]:
    """Return recipient addresses that a DSN reports as permanently failed.

    Anything that is not a delivery-status report (replies, auto-responders,
    delay notices, 4.x.x temporary failures) yields an empty list.
    """
    msg = email.message_from_bytes(raw_message, policy=email.policy.compat32)
    if msg.get_content_type() != "multipart/report":
        return []
    if (msg.get_param("report-type") or "").lower() != "delivery-status":
        return []
    failed: list[str] = []
    for part in msg.walk():
        if part.get_content_type() != "message/delivery-status":
            continue
        # The payload is a list of header blocks: one per-message block, then
        # one block per recipient.
        blocks = part.get_payload()
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, Message):
                continue
            action = (block.get("Action") or "").strip().lower()
            status = (block.get("Status") or "").strip()
            recipient = _addr(block.get("Final-Recipient") or block.get("Original-Recipient"))
            if action == "failed" and status.startswith("5") and "@" in recipient:
                failed.append(recipient)
    return sorted(set(failed))


def _was_sent_live(repo: Repository, address: str) -> bool:
    row = repo._fetchone(
        "SELECT 1 FROM send_log WHERE lower(recipient) = ? AND mode = 'live' AND status = 'sent' LIMIT 1",
        (address,),
    )
    return row is not None


def bounce_processing_configured(settings: Settings) -> bool:
    return bool(settings.bounce_email and settings.bounce_email_password and settings.bounce_imap_host)


def process_bounce_mailbox(
    settings: Settings,
    repo: Repository,
    imap_factory: Callable[..., Any] = imaplib.IMAP4_SSL,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Read unread DSNs from the bounce mailbox and suppress hard-bounced recipients."""
    summary: dict[str, Any] = {
        "status": "not_configured",
        "messages_checked": 0,
        "hard_bounces": 0,
        "suppressed": [],
        "ignored_unknown_recipients": 0,
        "fetch_failures": 0,
        "error_code": None,
    }
    if not bounce_processing_configured(settings):
        return summary

    try:
        imap = imap_factory(
            settings.bounce_imap_host,
            settings.bounce_imap_port,
            ssl_context=ssl.create_default_context(),
            timeout=timeout,
        )
    except (OSError, imaplib.IMAP4.error):
        summary.update(status="failed", error_code="IMAP_CONNECT_FAILED")
        return summary

    try:
        try:
            imap.login(settings.bounce_email, settings.bounce_email_password)
        except imaplib.IMAP4.error:
            summary.update(status="failed", error_code="IMAP_AUTH_FAILED")
            return summary
        imap.select("INBOX")
        typ, data = imap.search(None, "UNSEEN")
        ids = (data[0].split() if typ == "OK" and data and data[0] else [])[:MAX_MESSAGES_PER_RUN]
        for msg_id in ids:
            # BODY.PEEK keeps the message unread until it has been handled.
            typ, fetched = imap.fetch(msg_id, "(BODY.PEEK[])")
            raw = next((item[1] for item in fetched or [] if isinstance(item, tuple)), None) if typ == "OK" else None
            if not isinstance(raw, (bytes, bytearray)):
                # Leave it unread so the next run retries it; never mark an unread bounce as handled.
                summary["fetch_failures"] += 1
                continue
            summary["messages_checked"] += 1
            for address in parse_hard_bounces(raw):
                summary["hard_bounces"] += 1
                if not _was_sent_live(repo, address):
                    summary["ignored_unknown_recipients"] += 1
                    continue
                if not repo.is_suppressed(address):
                    repo.add_suppression(address, reason=BOUNCE_SUPPRESSION_REASON, actor="bounce-processor")
                    summary["suppressed"].append(address)
            imap.store(msg_id, "+FLAGS", "\\Seen")
        if summary["fetch_failures"]:
            summary.update(status="partial", error_code="IMAP_FETCH_FAILED")
        else:
            summary["status"] = "completed"
    except (OSError, imaplib.IMAP4.error):
        summary.update(status="failed", error_code="IMAP_PROCESSING_FAILED")
    finally:
        try:
            imap.logout()
        except Exception:
            pass

    logger.info(
        event="bounce_processing",
        component="bounces",
        action="process_mailbox",
        details={k: (len(v) if isinstance(v, list) else v) for k, v in summary.items()},
    )
    return summary


def main() -> int:
    settings = Settings.from_environment()
    if not bounce_processing_configured(settings):
        print("Bounce processing not configured (BOUNCE_EMAIL / BOUNCE_EMAIL_PASSWORD); nothing to do.")
        return 0
    repo = Repository(settings.database_path)
    try:
        result = process_bounce_mailbox(settings, repo)
    finally:
        repo.close()
    print(
        f"status={result['status']} checked={result['messages_checked']} "
        f"hard_bounces={result['hard_bounces']} suppressed={len(result['suppressed'])} "
        f"fetch_failures={result['fetch_failures']} error={result['error_code']}"
    )
    return 0 if result["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
