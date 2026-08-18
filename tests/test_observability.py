from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from uuid import uuid4

from naturwell.logging import get_request_id, redact_sensitive_data, set_request_id
from naturwell.repository import Repository


class ObservabilityAndAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.test_dir = tempfile.mkdtemp(prefix="naturwell_obs_test_")
        self.db_path = os.path.join(self.test_dir, "test.db")
        self.repo = Repository(self.db_path)

    def tearDown(self) -> None:
        self.repo.close()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    # 1. Audit Log Immutability Triggers (No UPDATE, No DELETE)
    def test_01_audit_log_immutable_triggers(self) -> None:
        # Insert audit log entry
        self.repo.audit("test_action", "test_entity", "entity_1", actor="operator_1")
        logs = self.repo.list_audit_logs()
        self.assertEqual(len(logs), 1)
        audit_id = logs[0]["id"]

        # Attempt to UPDATE audit_log directly via SQL - MUST FAIL via Trigger
        with self.assertRaises(sqlite3.DatabaseError):
            self.repo._write("UPDATE audit_log SET action = 'tampered' WHERE id = ?", (audit_id,))

        # Attempt to DELETE from audit_log directly via SQL - MUST FAIL via Trigger
        with self.assertRaises(sqlite3.DatabaseError):
            self.repo._write("DELETE FROM audit_log WHERE id = ?", (audit_id,))

        # Verify entry remains unchanged
        logs_after = self.repo.list_audit_logs()
        self.assertEqual(len(logs_after), 1)
        self.assertEqual(logs_after[0]["action"], "test_action")

    # 2. Multi-Field Audit Log Filtering & Pagination
    def test_02_audit_log_query_filtering(self) -> None:
        self.repo.audit("action_a", "lead", "lead_1", actor="alice")
        self.repo.audit("action_b", "lead", "lead_2", actor="bob")
        self.repo.audit("action_c", "campaign", "camp_1", actor="alice")

        # Filter by action
        res_action = self.repo.list_audit_logs(action="action_a")
        self.assertEqual(len(res_action), 1)
        self.assertEqual(res_action[0]["action"], "action_a")

        # Filter by actor
        res_actor = self.repo.list_audit_logs(actor="alice")
        self.assertEqual(len(res_actor), 2)

        # Filter by entity_type
        res_entity = self.repo.list_audit_logs(entity_type="campaign")
        self.assertEqual(len(res_entity), 1)

        # Pagination limit
        res_page = self.repo.list_audit_logs(limit=2)
        self.assertEqual(len(res_page), 2)

    # 3. Sensitive Data Redaction
    def test_03_sensitive_data_redaction(self) -> None:
        sensitive_payload = {
            "user": "admin",
            "password": "SuperSecretPassword123!",
            "token": "bearer-xyz-secret-token",
            "smtp_password": "smtp_pass_secret",
            "nested": {
                "api_key": "sk-1234567890",
                "normal_field": "public_value",
            },
        }

        sanitized = redact_sensitive_data(sensitive_payload)
        self.assertEqual(sanitized["password"], "[REDACTED]")
        self.assertEqual(sanitized["token"], "[REDACTED]")
        self.assertEqual(sanitized["smtp_password"], "[REDACTED]")
        self.assertEqual(sanitized["nested"]["api_key"], "[REDACTED]")
        self.assertEqual(sanitized["nested"]["normal_field"], "public_value")

    # 4. ContextVar Request ID Tracking
    def test_04_request_id_context_var(self) -> None:
        req_id = str(uuid4())
        set_request_id(req_id)
        self.assertEqual(get_request_id(), req_id)


if __name__ == "__main__":
    unittest.main()
