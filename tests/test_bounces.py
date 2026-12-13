"""Dedicated bounce mailbox: DSN parsing, suppression, envelope sender."""
from __future__ import annotations

import imaplib
import smtplib
import unittest
from dataclasses import replace
from unittest import mock

from naturwell.bounces import parse_hard_bounces, process_bounce_mailbox
from naturwell.services import OutboundMailer
from test_rebinding_double_send_unsubscribe import _LiveSendFixture

SENT_TO = "kontakt@pin-klinik.de"


def dsn(recipient: str, action: str = "failed", status: str = "5.1.1") -> bytes:
    return (
        "From: Mail Delivery System <MAILER-DAEMON@mx.example>\r\n"
        "To: bounces@naturwell.com.tr\r\n"
        "Subject: Undelivered Mail Returned to Sender\r\n"
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/report; report-type=delivery-status; boundary="B"\r\n'
        "\r\n"
        "--B\r\nContent-Type: text/plain\r\n\r\nDelivery failed.\r\n"
        "--B\r\nContent-Type: message/delivery-status\r\n\r\n"
        "Reporting-MTA: dns; mx.example\r\n\r\n"
        f"Final-Recipient: rfc822; {recipient}\r\n"
        f"Action: {action}\r\n"
        f"Status: {status}\r\n"
        "\r\n--B--\r\n"
    ).encode()


REPLY = (
    b"From: Dr. Muster <" + SENT_TO.encode() + b">\r\nTo: bounces@naturwell.com.tr\r\n"
    b"Subject: Re: Kooperation\r\nContent-Type: text/plain\r\n\r\nBitte abmelden.\r\n"
)


class FakeIMAP:
    def __init__(self, messages: dict[bytes, bytes], fail_login: bool = False, fail_fetch: set[bytes] = frozenset()) -> None:
        self.messages, self.fail_login, self.fail_fetch = messages, fail_login, fail_fetch
        self.seen: list[bytes] = []
        self.fetch_specs: list[str] = []
        self.logged_out = False

    def __call__(self, host, port, ssl_context=None, timeout=None):
        self.host, self.port = host, port
        return self

    def login(self, user, password):
        if self.fail_login:
            raise imaplib.IMAP4.error("auth")
        self.user = user

    def select(self, box):
        self.box = box
        return "OK", [b"1"]

    def search(self, charset, criterion):
        self.criterion = criterion
        return "OK", [b" ".join(self.messages)]

    def fetch(self, msg_id, spec):
        self.fetch_specs.append(spec)
        if msg_id in self.fail_fetch:
            return "NO", [b"fetch failed"]
        return "OK", [(msg_id + b" (BODY[] {1})", self.messages[msg_id]), b")"]

    def store(self, msg_id, op, flag):
        self.seen.append(msg_id)

    def logout(self):
        self.logged_out = True


class ParseTests(unittest.TestCase):
    def test_permanent_failure_is_a_hard_bounce(self) -> None:
        self.assertEqual(parse_hard_bounces(dsn("Kontakt@Pin-Klinik.de")), [SENT_TO])

    def test_temporary_failure_and_delay_are_ignored(self) -> None:
        self.assertEqual(parse_hard_bounces(dsn(SENT_TO, status="4.2.2")), [])
        self.assertEqual(parse_hard_bounces(dsn(SENT_TO, action="delayed", status="4.4.7")), [])

    def test_human_reply_is_not_a_bounce(self) -> None:
        self.assertEqual(parse_hard_bounces(REPLY), [])
        self.assertEqual(parse_hard_bounces(b""), [])


class ProcessTests(_LiveSendFixture):
    def setUp(self) -> None:
        super().setUp()
        self.settings = replace(self.settings, bounce_email="bounces@naturwell.com.tr", bounce_email_password="pw")
        self.repo.log_send(self.draft_id, None, SENT_TO, "live", "sent")

    def test_hard_bounce_for_mailed_address_is_suppressed(self) -> None:
        imap = FakeIMAP({b"1": dsn(SENT_TO), b"2": dsn("stranger@other.de"), b"3": REPLY})
        result = process_bounce_mailbox(self.settings, self.repo, imap_factory=imap)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["suppressed"], [SENT_TO])
        self.assertEqual(result["ignored_unknown_recipients"], 1)
        self.assertTrue(self.repo.is_suppressed(SENT_TO))
        self.assertFalse(self.repo.is_suppressed("stranger@other.de"))
        # Only unread mail is read, without marking it read until handled; then all are marked.
        self.assertEqual(imap.criterion, "UNSEEN")
        self.assertEqual(set(imap.fetch_specs), {"(BODY.PEEK[])"})
        self.assertEqual(imap.seen, [b"1", b"2", b"3"])
        self.assertEqual((imap.user, imap.host, imap.port), ("bounces@naturwell.com.tr", "imap.hostinger.com", 993))
        self.assertTrue(imap.logged_out)

    def test_failed_fetch_leaves_message_unread_for_retry(self) -> None:
        imap = FakeIMAP({b"1": dsn(SENT_TO), b"2": REPLY}, fail_fetch={b"1"})
        result = process_bounce_mailbox(self.settings, self.repo, imap_factory=imap)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["error_code"], "IMAP_FETCH_FAILED")
        self.assertEqual(result["fetch_failures"], 1)
        self.assertEqual(imap.seen, [b"2"])
        self.assertFalse(self.repo.is_suppressed(SENT_TO))
        # The next run fetches it successfully and handles it.
        imap.fail_fetch = set()
        imap.seen = []
        self.assertEqual(process_bounce_mailbox(self.settings, self.repo, imap_factory=imap)["status"], "completed")
        self.assertTrue(self.repo.is_suppressed(SENT_TO))

    def test_simulated_send_does_not_qualify_for_suppression(self) -> None:
        self.repo.log_send(self.draft_id, None, "sim@other.de", "test", "simulated")
        result = process_bounce_mailbox(self.settings, self.repo, imap_factory=FakeIMAP({b"1": dsn("sim@other.de")}))
        self.assertEqual(result["suppressed"], [])

    def test_not_configured_does_not_connect(self) -> None:
        factory = mock.Mock()
        result = process_bounce_mailbox(replace(self.settings, bounce_email=""), self.repo, imap_factory=factory)
        self.assertEqual(result["status"], "not_configured")
        factory.assert_not_called()

    def test_auth_failure_is_reported(self) -> None:
        result = process_bounce_mailbox(self.settings, self.repo, imap_factory=FakeIMAP({}, fail_login=True))
        self.assertEqual(result["error_code"], "IMAP_AUTH_FAILED")


class EnvelopeSenderTests(_LiveSendFixture):
    def test_live_send_uses_bounce_mailbox_as_envelope_sender(self) -> None:
        mailer = OutboundMailer(self.repo, replace(self.settings, bounce_email="bounces@naturwell.com.tr"))
        with mock.patch("naturwell.services.smtplib.SMTP_SSL") as smtp:
            result = mailer.execute_intent(self._intent())
        self.assertEqual(result["status"], "sent")
        call = smtp.return_value.__enter__.return_value.send_message.call_args
        self.assertEqual(call.kwargs["from_addr"], "bounces@naturwell.com.tr")
        self.assertIn("info@naturwell.com.tr", call.args[0]["From"])

    def test_without_bounce_mailbox_envelope_is_unchanged(self) -> None:
        with mock.patch("naturwell.services.smtplib.SMTP_SSL") as smtp:
            OutboundMailer(self.repo, self.settings).execute_intent(self._intent())
        self.assertIsNone(smtp.return_value.__enter__.return_value.send_message.call_args.kwargs["from_addr"])

    def test_refused_envelope_sender_fails_without_fallback(self) -> None:
        mailer = OutboundMailer(self.repo, replace(self.settings, bounce_email="bounces@naturwell.com.tr"))
        with mock.patch("naturwell.services.smtplib.SMTP_SSL") as smtp:
            conn = smtp.return_value.__enter__.return_value
            conn.send_message.side_effect = smtplib.SMTPSenderRefused(553, b"sender mismatch", "bounces@naturwell.com.tr")
            intent_id = self._intent()
            result = mailer.execute_intent(intent_id)
        self.assertEqual(result["error_code"], "BOUNCE_SENDER_REJECTED")
        self.assertEqual(conn.send_message.call_count, 1)
        self.assertEqual(self.repo.get_execution_intent(intent_id)["status"], "failed")


    def _verify(self, mail_code: int) -> dict:
        settings = replace(self.settings, bounce_email="bounces@naturwell.com.tr", hostinger_email_password="pw")
        with mock.patch("naturwell.services.socket.getaddrinfo"), \
                mock.patch("naturwell.services.socket.create_connection"), \
                mock.patch("naturwell.services.ssl.create_default_context"), \
                mock.patch("naturwell.services.smtplib.SMTP_SSL") as smtp:
            conn = smtp.return_value.__enter__.return_value
            conn.mail.return_value = (mail_code, b"")
            result = OutboundMailer(self.repo, settings).verify_smtp()
        conn.send_message.assert_not_called()
        conn.rset.assert_called_once()
        return result

    def test_verify_reports_accepted_bounce_sender(self) -> None:
        result = self._verify(250)
        self.assertEqual((result["status"], result["bounce_sender"]), ("verified", "ok"))

    def test_verify_reports_rejected_bounce_sender(self) -> None:
        result = self._verify(553)
        self.assertEqual((result["error_code"], result["bounce_sender"]), ("BOUNCE_SENDER_REJECTED", "rejected"))


if __name__ == "__main__":
    unittest.main()
