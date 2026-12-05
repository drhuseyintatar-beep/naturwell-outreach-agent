"""Tests for O2 (DNS rebinding), O6 (concurrent double send) and recipient opt-out."""
from __future__ import annotations

import gc
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock
from uuid import uuid4

import httpcore
from fastapi.testclient import TestClient

import naturwell.api as api_module
from naturwell.config import Settings
from naturwell.execution_governance import ExecutionEligibilityEngine
from naturwell.models import EmailDraft, Evidence, ExecutionIntent, LeadInput, OutreachCampaign
from naturwell.repository import Repository, now
from naturwell.scraper import PinnedResolutionBackend, SafeHttpFetcher, build_pinned_transport
from naturwell.services import OutboundMailer, build_outreach_draft_content
from naturwell.unsubscribe import make_token, verify_token

PUBLIC_IP = "93.184.216.34"
SECRET = "unit-test-unsubscribe-secret"


# --- O2: DNS rebinding --------------------------------------------------------
class PinnedResolutionTests(unittest.TestCase):
    def test_private_answer_rejected_at_connect(self) -> None:
        backend = PinnedResolutionBackend(resolver=lambda host: ["127.0.0.1"])
        with self.assertRaises(httpcore.ConnectError) as ctx:
            backend.connect_tcp("evil.example.de", 443)
        self.assertIn("SSRF_BLOCKED_AT_CONNECT", str(ctx.exception))

    def test_mixed_answers_rejected(self) -> None:
        backend = PinnedResolutionBackend(resolver=lambda host: [PUBLIC_IP, "10.0.0.5"])
        with self.assertRaises(httpcore.ConnectError):
            backend.connect_tcp("mixed.example.de", 443)

    def test_connects_to_the_validated_ip(self) -> None:
        backend = PinnedResolutionBackend(resolver=lambda host: [PUBLIC_IP])
        with mock.patch.object(httpcore.SyncBackend, "connect_tcp", return_value="stream") as parent:
            backend.connect_tcp("klinik.example.de", 443, timeout=5.0)
        self.assertEqual(parent.call_args.args[0], PUBLIC_IP)

    def test_falls_back_across_validated_addresses_ipv4_first(self) -> None:
        backend = PinnedResolutionBackend(resolver=lambda host: ["2606:2800:220:1::1", PUBLIC_IP, "93.184.216.35"])
        tried: list[str] = []

        def fake_connect(self_, ip, port, **kwargs):
            tried.append(ip)
            if ip == PUBLIC_IP:
                raise httpcore.ConnectError("unreachable")
            return "stream"

        with mock.patch.object(httpcore.SyncBackend, "connect_tcp", fake_connect):
            self.assertEqual(backend.connect_tcp("klinik.example.de", 443), "stream")
        self.assertEqual(tried, [PUBLIC_IP, "93.184.216.35"])

    def test_all_addresses_failing_raises_last_error(self) -> None:
        backend = PinnedResolutionBackend(resolver=lambda host: [PUBLIC_IP, "2606:2800:220:1::1"])
        with mock.patch.object(httpcore.SyncBackend, "connect_tcp", side_effect=httpcore.ConnectError("down")):
            with self.assertRaises(httpcore.ConnectError):
                backend.connect_tcp("klinik.example.de", 443)

    def test_rebinding_between_validation_and_connect_is_blocked(self) -> None:
        answers = iter([[PUBLIC_IP], ["169.254.169.254"]])
        fetcher = SafeHttpFetcher(dns_resolver=lambda host: next(answers))
        html, status, info = fetcher.fetch("https://rebind.example.de/")
        self.assertIsNone(html)
        self.assertIn("SSRF_BLOCKED_AT_CONNECT", info)

    def test_pinned_transport_installs_backend(self) -> None:
        transport = build_pinned_transport()
        self.assertIsInstance(transport._pool._network_backend, PinnedResolutionBackend)


class _LiveSendFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = str(Path(self.temp.name) / "o6.db")
        self.repo = Repository(self.db_path)
        self.settings = Settings(
            database_path=self.db_path,
            test_mode=False,
            require_human_approval=True,
            hostinger_email="info@naturwell.com.tr",
            hostinger_email_password="x",
            outreach_execution_enabled=True,
            outreach_send_kill_switch=False,
            public_base_url="https://outreach.example.test",
            unsubscribe_secret=SECRET,
        )
        self.lead_id = self.repo.add_lead(
            LeadInput(
                company_name="Pin Klinik GmbH",
                website_url="https://pin-klinik.de",
                market="DE",
                sector="International Patient Coordination",
                contact_email="kontakt@pin-klinik.de",
                evidence=[Evidence("https://pin-klinik.de", "Patientenkoordination", "service")],
            )
        )
        self.campaign_id = self.repo.create_outreach_campaign(
            OutreachCampaign(
                id=str(uuid4()), name="Pin", market="DE", language="de",
                status="running", execution_enabled=True, send_kill_switch=False,
            ),
            [self.lead_id],
        )
        self.recipient = self.repo.list_campaign_recipients(self.campaign_id)[0]
        lead = self.repo.get_lead(self.lead_id)
        lang, subjects, body, context = build_outreach_draft_content(lead, "de")
        self.draft_id = str(uuid4())
        self.repo.create_email_draft(EmailDraft(
            id=self.draft_id, campaign_id=self.campaign_id, recipient_id=self.recipient["id"],
            lead_id=self.lead_id, subject=subjects[0], subject_variants=subjects,
            selected_subject=subjects[0], body_text=body, language=lang,
            personalization_context=context, status="generated", validation_status="passed",
        ))
        self.repo.approve_email_draft(self.draft_id, "reviewer")

    def tearDown(self) -> None:
        if hasattr(self.repo, "close"):
            self.repo.close()
        gc.collect()
        self.temp.cleanup()

    def _intent(self, status: str = "created") -> str:
        intent_id = str(uuid4())
        self.repo.create_execution_intent(ExecutionIntent(
            id=intent_id, campaign_id=self.campaign_id, recipient_id=self.recipient["id"],
            draft_id=self.draft_id, approval_id=None, created_at=now(), status=status,
            policy_version="v1", eligibility_snapshot={}, simulation_only=False, provider="mock",
            idempotency_key=None, error_code=None, requested_by="test", executed_at=None,
        ))
        return intent_id


# --- O6: concurrent double send ------------------------------------------------
class SendClaimTests(_LiveSendFixture):
    def test_only_one_intent_per_recipient_can_claim(self) -> None:
        first, second = self._intent("eligible"), self._intent("eligible")
        self.assertTrue(self.repo.claim_execution_intent_for_send(first))
        self.assertFalse(self.repo.claim_execution_intent_for_send(second))
        self.assertFalse(self.repo.claim_execution_intent_for_send(first))

    def test_in_flight_send_blocks_eligibility(self) -> None:
        self.assertTrue(self.repo.claim_execution_intent_for_send(self._intent("eligible")))
        blockers = ExecutionEligibilityEngine(self.repo, self.settings).check_eligibility(
            self.draft_id, simulation_only=False
        ).blocking_reasons
        self.assertIn("PRIOR_EXECUTION_EXISTS", blockers)

    def test_race_past_eligibility_sends_once(self) -> None:
        # Both requests passed eligibility before either recorded a send.
        first, second = self._intent(), self._intent()
        mailer = OutboundMailer(self.repo, self.settings)
        passed = mock.Mock(eligible=True, blocking_reasons=[])
        with mock.patch("naturwell.services.ExecutionEligibilityEngine") as engine, \
                mock.patch("naturwell.services.smtplib.SMTP_SSL") as smtp:
            engine.return_value.check_eligibility.return_value = passed
            r1 = mailer.execute_intent(first)
            r2 = mailer.execute_intent(second)
        self.assertEqual(r1["status"], "sent")
        self.assertEqual(r2["error_code"], "SEND_ALREADY_IN_PROGRESS")
        self.assertEqual(smtp.return_value.__enter__.return_value.send_message.call_count, 1)
        self.assertEqual(self.repo.get_execution_intent(first)["status"], "executed")


# --- Opt-out -------------------------------------------------------------------
class UnsubscribeTests(_LiveSendFixture):
    def test_token_round_trip_and_tamper(self) -> None:
        token = make_token("Kontakt@Pin-Klinik.de", SECRET)
        self.assertEqual(verify_token(token, SECRET), "kontakt@pin-klinik.de")
        self.assertIsNone(verify_token(token, "other-secret"))
        payload, sig = token.split(".")
        forged = make_token("someone@else.de", SECRET).split(".")[0] + "." + sig
        self.assertIsNone(verify_token(forged, SECRET))
        self.assertIsNone(verify_token("garbage", SECRET))

    def test_live_mail_carries_opt_out(self) -> None:
        mailer = OutboundMailer(self.repo, self.settings)
        with mock.patch("naturwell.services.smtplib.SMTP_SSL") as smtp:
            result = mailer.execute_intent(self._intent())
        self.assertEqual(result["status"], "sent")
        message = smtp.return_value.__enter__.return_value.send_message.call_args.args[0]
        self.assertIn("https://outreach.example.test/unsubscribe?t=", message["List-Unsubscribe"])
        self.assertIn("mailto:info@naturwell.com.tr?subject=unsubscribe", message["List-Unsubscribe"])
        self.assertEqual(message["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")
        self.assertIn("keine weiteren Nachrichten", message.get_content())

    def test_without_public_url_falls_back_to_mailto(self) -> None:
        mailer = OutboundMailer(self.repo, replace(self.settings, public_base_url=""))
        draft = dict(self.repo.get_email_draft(self.draft_id))
        message = mailer.build_outreach_message(draft, "kontakt@pin-klinik.de")
        self.assertEqual(message["List-Unsubscribe"], "<mailto:info@naturwell.com.tr?subject=unsubscribe>")
        self.assertIsNone(message["List-Unsubscribe-Post"])
        self.assertIn("Abmelden", message.get_content())

    def test_unsubscribe_endpoints(self) -> None:
        orig = (api_module.repo, api_module.settings)
        api_module.repo, api_module.settings = self.repo, self.settings
        try:
            client = TestClient(api_module.app)
            token = make_token("kontakt@pin-klinik.de", SECRET)

            page = client.get(f"/unsubscribe?t={token}")
            self.assertEqual(page.status_code, 200)
            self.assertFalse(self.repo.is_suppressed("kontakt@pin-klinik.de"))  # GET never unsubscribes

            done = client.post(f"/unsubscribe?t={token}", data={"List-Unsubscribe": "One-Click"})
            self.assertEqual(done.status_code, 200)
            self.assertTrue(self.repo.is_suppressed("kontakt@pin-klinik.de"))

            self.assertEqual(client.post("/unsubscribe?t=forged.token").status_code, 400)
            self.assertEqual(client.get("/unsubscribe").status_code, 400)

            blockers = ExecutionEligibilityEngine(self.repo, self.settings).check_eligibility(
                self.draft_id, simulation_only=False
            ).blocking_reasons
            self.assertIn("SUPPRESSION_ACTIVE", blockers)
        finally:
            api_module.repo, api_module.settings = orig


if __name__ == "__main__":
    unittest.main()
