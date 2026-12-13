"""Daily live-send cap: MAX_LIVE_SENDS_PER_DAY live e-mails per rolling 24 hours."""
import gc
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from naturwell.config import Settings
from naturwell.execution_governance import ExecutionEligibilityEngine
from naturwell.models import ExecutionIntent
from naturwell.repository import Repository


class TestDailySendCap(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.repo = Repository(str(Path(self.temp.name) / "cap.db"))
        self.now = datetime.now(timezone.utc)
        ts = self.now.isoformat()
        self.lead_id = "lead-cap"
        self.repo._write(
            "INSERT INTO leads (id, company_name, website_url, website_key, market, sector, contact_email, website_languages, evidence, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.lead_id, "Cap Co", "https://cap.example", "cap.example", "DE", "reha", "cap@example.de", "de", "[]", ts),
        )
        self.repo._write(
            "INSERT INTO outreach_campaigns (id, name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            ("camp-base", "Base", "running", ts, ts),
        )
        self.repo._write(
            "INSERT INTO campaign_recipients (id, campaign_id, lead_id, email, company_name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("rec-base", "camp-base", self.lead_id, "cap@example.de", "Cap Co", "queued", ts, ts),
        )
        self.draft_id = "draft-base"
        self.repo._write(
            "INSERT INTO email_drafts (id, campaign_id, recipient_id, lead_id, subject, body_text, language, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (self.draft_id, "camp-base", "rec-base", self.lead_id, "Hello", "Body", "de", "approved", ts, ts),
        )

    def tearDown(self):
        self.repo.close()
        gc.collect()
        self.temp.cleanup()

    def engine(self, cap: int) -> ExecutionEligibilityEngine:
        settings = Settings(database_path=":memory:", test_mode=False, max_live_sends_per_day=cap)
        return ExecutionEligibilityEngine(self.repo, settings)

    def add_intents(self, count: int, status: str, age: timedelta) -> list[str]:
        created = (self.now - age).isoformat()
        ids = []
        for i in range(count):
            camp_id, rec_id = f"camp-{status}-{age}-{i}", f"rec-{status}-{age}-{i}"
            self.repo._write(
                "INSERT INTO outreach_campaigns (id, name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (camp_id, "Camp", "running", created, created),
            )
            self.repo._write(
                "INSERT INTO campaign_recipients (id, campaign_id, lead_id, email, company_name, status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rec_id, camp_id, self.lead_id, f"{rec_id}@example.de", "Cap Co", "queued", created, created),
            )
            intent_id = str(uuid4())
            ids.append(intent_id)
            self.repo.create_execution_intent(ExecutionIntent(
                id=intent_id, campaign_id=camp_id, recipient_id=rec_id, draft_id=self.draft_id,
                approval_id=None, created_at=created, status=status, policy_version="v1",
                eligibility_snapshot={}, simulation_only=status == "simulated", provider="smtp",
            ))
        return ids

    def check(self, cap: int, simulation_only: bool = False):
        return self.engine(cap).check_rate_limits("new-camp", "new-rec", "new@example.de", simulation_only=simulation_only)

    def test_cap_reached_blocks_live_send(self):
        self.add_intents(3, "executed", timedelta(hours=2))
        self.assertEqual(self.check(3), (True, "DAILY_SEND_CAP_REACHED"))

    def test_in_flight_sends_count_toward_cap(self):
        self.add_intents(2, "executed", timedelta(hours=1))
        self.add_intents(1, "sending", timedelta(hours=1))
        self.assertEqual(self.check(3), (True, "DAILY_SEND_CAP_REACHED"))

    def test_below_cap_allows_live_send(self):
        self.add_intents(2, "executed", timedelta(hours=2))
        self.assertEqual(self.check(3), (False, None))

    def test_sends_older_than_24_hours_do_not_count(self):
        self.add_intents(5, "executed", timedelta(hours=25))
        self.assertEqual(self.check(3), (False, None))

    def test_simulations_neither_count_nor_are_capped(self):
        self.add_intents(5, "simulated", timedelta(hours=2))
        self.assertEqual(self.check(3), (False, None))
        self.add_intents(5, "executed", timedelta(hours=2))
        self.assertEqual(self.check(3, simulation_only=True), (False, None))

    def test_zero_cap_blocks_every_live_send(self):
        self.assertEqual(self.check(0), (True, "DAILY_SEND_CAP_REACHED"))

    def test_env_var_sets_cap_and_default_is_30(self):
        with patch.dict(os.environ, {"MAX_LIVE_SENDS_PER_DAY": "12"}):
            self.assertEqual(Settings.from_environment().max_live_sends_per_day, 12)
        env = {k: v for k, v in os.environ.items() if k != "MAX_LIVE_SENDS_PER_DAY"}
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(Settings.from_environment().max_live_sends_per_day, 30)

    def test_claim_rechecks_cap_under_lock(self):
        # Two live sends for different recipients both passed the eligibility read
        # with one slot left; only the first claim may win.
        self.add_intents(2, "executed", timedelta(hours=3))
        first, second = self.add_intents(2, "created", timedelta(minutes=1))
        self.assertIsNone(self.repo.reserve_live_send(first, daily_cap=3))
        self.assertEqual(self.repo.reserve_live_send(second, daily_cap=3), "DAILY_SEND_CAP_REACHED")
        self.assertEqual(self.repo.get_execution_intent(first)["status"], "sending")
        self.assertEqual(self.repo.get_execution_intent(second)["status"], "created")

    def test_claim_without_cap_keeps_old_behaviour(self):
        self.add_intents(5, "executed", timedelta(hours=3))
        (intent_id,) = self.add_intents(1, "created", timedelta(minutes=1))
        self.assertTrue(self.repo.claim_execution_intent_for_send(intent_id))
        self.assertFalse(self.repo.claim_execution_intent_for_send(intent_id))


if __name__ == "__main__":
    unittest.main()
