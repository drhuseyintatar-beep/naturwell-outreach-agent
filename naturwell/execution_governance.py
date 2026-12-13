from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Literal, NamedTuple, Optional, Tuple
import json

from .models import Evidence, EmailDraft, OutreachCampaign, CampaignRecipient, ExecutionIntent
from .repository import Repository
from .config import Settings


# Draft statuses that carry a valid human approval. "simulated" is an approved
# draft that has also passed a dry run; simulation never clears approval fields.
APPROVED_DRAFT_STATUSES = ("approved", "simulated")


def _counted_statuses(simulation_only: bool) -> str:
    """SQL literal list of intent statuses that count as a prior send.

    Dry runs count both simulated and executed intents (unchanged behaviour).
    Live sends count only live intents (in flight or executed), so a rehearsal
    never blocks the real send it rehearsed. Values are constants, never user input.
    """
    return "'simulated', 'executed'" if simulation_only else "'sending', 'executed'"


class EligibilityResult(NamedTuple):
    eligible: bool
    reasons: list[str]
    blocking_reasons: list[str]
    warnings: list[str]
    checked_at: str
    policy_version: str


def calculate_execution_cost(draft_body: str) -> float:
    """
    Deterministic calculation: flat $0.0005 per send + $0.00001 per character of email body.
    Keep it strictly deterministic.
    """
    body_len = len(draft_body or "")
    ai_cost = body_len * 0.00001
    flat_cost = 0.0005
    return flat_cost + ai_cost


class ExecutionEligibilityEngine:
    def __init__(self, repo: Repository, settings: Settings):
        self.repo = repo
        self.settings = settings
        self.policy_version = "v1"

    def check_eligibility(self, draft_id: str, simulation_only: bool = True) -> EligibilityResult:
        reasons: list[str] = []
        blocking_reasons: list[str] = []
        warnings: list[str] = []
        checked_at = datetime.now(timezone.utc).isoformat()

        # 1. Global Kill Switch check (live only)
        exec_enabled = getattr(self.settings, "outreach_execution_enabled", False)
        kill_switch = getattr(self.settings, "outreach_send_kill_switch", True)

        if not simulation_only:
            if not exec_enabled:
                blocking_reasons.append("EXECUTION_DISABLED")
            if kill_switch:
                blocking_reasons.append("SEND_KILL_SWITCH_ACTIVE")

        # Load draft
        try:
            draft_row = self.repo.get_email_draft(draft_id)
            draft = dict(draft_row)
        except KeyError:
            blocking_reasons.append("DRAFT_NOT_FOUND")
            return EligibilityResult(
                eligible=False,
                reasons=reasons,
                blocking_reasons=blocking_reasons,
                warnings=warnings,
                checked_at=checked_at,
                policy_version=self.policy_version
            )

        # Load campaign
        campaign_id = draft["campaign_id"]
        try:
            campaign_row = self.repo.get_outreach_campaign(campaign_id)
            campaign = dict(campaign_row)
        except KeyError:
            blocking_reasons.append("CAMPAIGN_NOT_FOUND")
            return EligibilityResult(
                eligible=False,
                reasons=reasons,
                blocking_reasons=blocking_reasons,
                warnings=warnings,
                checked_at=checked_at,
                policy_version=self.policy_version
            )

        # Load recipient
        recipient_id = draft["recipient_id"]
        try:
            recipient_row = self.repo.get_campaign_recipient(recipient_id)
            recipient = dict(recipient_row)
        except KeyError:
            blocking_reasons.append("RECIPIENT_NOT_FOUND")
            return EligibilityResult(
                eligible=False,
                reasons=reasons,
                blocking_reasons=blocking_reasons,
                warnings=warnings,
                checked_at=checked_at,
                policy_version=self.policy_version
            )

        # Load lead
        lead_id = draft["lead_id"]
        try:
            lead_row = self.repo.get_lead(lead_id)
            lead = dict(lead_row)
        except KeyError:
            blocking_reasons.append("LEAD_NOT_FOUND")
            return EligibilityResult(
                eligible=False,
                reasons=reasons,
                blocking_reasons=blocking_reasons,
                warnings=warnings,
                checked_at=checked_at,
                policy_version=self.policy_version
            )

        # 2. Campaign active check
        camp_status = campaign["status"]
        if camp_status in ("completed", "cancelled"):
            blocking_reasons.append("CAMPAIGN_TERMINATED")
        elif camp_status not in ("running", "approved"):
            blocking_reasons.append("CAMPAIGN_NOT_ACTIVE")

        # 3. Campaign Kill Switch check (live only)
        camp_exec_enabled = bool(campaign.get("execution_enabled", 0))
        camp_kill_switch = bool(campaign.get("send_kill_switch", 1))

        if not simulation_only:
            if not camp_exec_enabled:
                blocking_reasons.append("CAMPAIGN_EXECUTION_DISABLED")
            if camp_kill_switch:
                blocking_reasons.append("CAMPAIGN_SEND_KILL_SWITCH_ACTIVE")

        # 4. Draft approved check (live only).
        # A "simulated" draft is an approved draft whose dry run succeeded; the
        # approval fields are untouched by simulation, so it stays sendable.
        if not simulation_only and draft["status"] not in APPROVED_DRAFT_STATUSES:
            blocking_reasons.append("DRAFT_NOT_APPROVED")
        if (
            not simulation_only
            and draft.get("approved_version") is not None
            and draft.get("approved_version") != draft.get("version")
        ):
            blocking_reasons.append("APPROVAL_VERSION_MISMATCH")

        # 5. Draft validation status check
        if draft["validation_status"] != "passed":
            blocking_reasons.append("DRAFT_VALIDATION_FAILED")

        # 6. Human approval exists (live only)
        if not simulation_only:
            approved_by = draft.get("approved_by")
            approved_at = draft.get("approved_at")
            if not approved_by or not approved_at:
                blocking_reasons.append("HUMAN_APPROVAL_MISSING")

            # 7. Approval has not expired
            if approved_at:
                try:
                    clean_approved_at = approved_at.replace("Z", "+00:00")
                    approved_dt = datetime.fromisoformat(clean_approved_at)
                    if approved_dt.tzinfo is None:
                        approved_dt = approved_dt.replace(tzinfo=timezone.utc)
                    now_dt = datetime.now(timezone.utc)
                    if approved_dt + timedelta(days=7) < now_dt:
                        blocking_reasons.append("HUMAN_APPROVAL_EXPIRED")
                except Exception:
                    blocking_reasons.append("HUMAN_APPROVAL_DATE_INVALID")

        # 8. Recipient suppression check
        rec_email = recipient["email"]
        lead_email = lead.get("contact_email")
        if self.repo.is_suppressed(rec_email) or (lead_email and self.repo.is_suppressed(lead_email)):
            blocking_reasons.append("SUPPRESSION_ACTIVE")

        # 9. No prior successful or duplicate execution check.
        # A live send is blocked only by a prior *live* send; a dry run must not
        # permanently lock the recipient out of the real send it was rehearsing.
        prior_statuses = _counted_statuses(simulation_only)
        cursor = self.repo._connection.cursor()
        try:
            cursor.execute(
                f"SELECT id FROM execution_intents WHERE recipient_id = ? AND status IN ({prior_statuses})",
                (recipient_id,)
            )
            if cursor.fetchone():
                blocking_reasons.append("PRIOR_EXECUTION_EXISTS")
        finally:
            cursor.close()

        # 10. TEST_MODE check (live only)
        if self.settings.test_mode and not simulation_only:
            blocking_reasons.append("TEST_MODE_BLOCK")

        # 11. REQUIRE_HUMAN_APPROVAL check (live only)
        if not simulation_only and self.settings.require_human_approval and draft["status"] not in APPROVED_DRAFT_STATUSES:
            blocking_reasons.append("APPROVAL_REQUIRED")

        # 12. External provider mode check (live only):
        # Allow approved live execution alongside external AI/Search providers only when
        # TEST_MODE is off and explicit live execution permission is enabled (kill switch off).
        if not simulation_only and self.settings.external_provider_mode:
            live_execution_authorized = (not self.settings.test_mode) and exec_enabled and (not kill_switch)
            if not live_execution_authorized:
                blocking_reasons.append("EXTERNAL_PROVIDER_MODE_ACTIVE")

        # 13. Rate limit check
        is_limited, limit_reason = self.check_rate_limits(
            campaign_id, recipient_id, rec_email, simulation_only=simulation_only
        )
        if is_limited and limit_reason:
            blocking_reasons.append(limit_reason)

        eligible = len(blocking_reasons) == 0
        if eligible:
            reasons.append("ALL_POLICIES_PASSED")

        return EligibilityResult(
            eligible=eligible,
            reasons=reasons,
            blocking_reasons=blocking_reasons,
            warnings=warnings,
            checked_at=checked_at,
            policy_version=self.policy_version
        )

    def check_rate_limits(
        self, campaign_id: str, recipient_id: str, email: str, simulation_only: bool = True
    ) -> Tuple[bool, Optional[str]]:
        counted = _counted_statuses(simulation_only)
        cursor = self.repo._connection.cursor()
        try:
            # 1. Recipient cooldown: 24 hours
            cooldown_ts = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
            cursor.execute(
                f"SELECT id FROM execution_intents WHERE recipient_id = ? AND status IN ({counted}) AND created_at >= ?",
                (recipient_id, cooldown_ts)
            )
            if cursor.fetchone():
                return True, "RECIPIENT_COOLDOWN_ACTIVE"

            # 2. Global rate limit: Max 100 within last 60 seconds
            one_min_ago = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
            cursor.execute(
                f"SELECT COUNT(*) as cnt FROM execution_intents WHERE status IN ({counted}) AND created_at >= ?",
                (one_min_ago,)
            )
            global_count = cursor.fetchone()["cnt"]
            if global_count >= 100:
                return True, "GLOBAL_RATE_LIMIT_EXCEEDED"

            # 3. Campaign rate limit: Max 10 per campaign within last 60 seconds
            cursor.execute(
                f"SELECT COUNT(*) as cnt FROM execution_intents WHERE campaign_id = ? AND status IN ({counted}) AND created_at >= ?",
                (campaign_id, one_min_ago)
            )
            campaign_count = cursor.fetchone()["cnt"]
            if campaign_count >= 10:
                return True, "CAMPAIGN_RATE_LIMIT_EXCEEDED"

            # 4. Daily live-send cap: live e-mails in the last rolling 24 hours,
            # across all campaigns. Simulations never count and are never capped.
            if not simulation_only:
                daily_cap = int(getattr(self.settings, "max_live_sends_per_day", 30))
                cursor.execute(
                    f"SELECT COUNT(*) as cnt FROM execution_intents WHERE status IN ({counted}) AND created_at >= ?",
                    (cooldown_ts,)
                )
                if cursor.fetchone()["cnt"] >= daily_cap:
                    return True, "DAILY_SEND_CAP_REACHED"

        finally:
            cursor.close()

        return False, None


class ExecutionDispatcher:
    def dispatch(self, intent: ExecutionIntent) -> None:
        raise NotImplementedError()


class DisabledExecutionDispatcher(ExecutionDispatcher):
    def dispatch(self, intent: ExecutionIntent) -> None:
        raise ValueError("EXECUTION_DISABLED")
