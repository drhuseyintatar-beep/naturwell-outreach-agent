from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _load_dotenv(path: Path = Path(".env")) -> None:
    """Load local development settings without logging their values."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class PilotPartnerTemplate:
    match_keyword: str
    subject_templates: tuple[str, ...]
    body_template: str


DEFAULT_PILOT_PARTNER_TEMPLATES: tuple[PilotPartnerTemplate, ...] = (
    PilotPartnerTemplate(
        match_keyword="travelmed",
        subject_templates=(
            "Exploring B2B Referral Alignment — {company_name} & Naturwell Healthcare",
            "Cross-Border Patient Transfer & Clinical Coordination — {company_name}",
            "Partnership Inquiry: Supporting {company_name} in Türkiye",
        ),
        body_template=(
            "Hello {name},\n\n"
            "We are reaching out having reviewed {company_name}'s established medical travel facilitation and patient transfer services connecting patients with international clinical destinations.\n\n"
            "Your structured coordination of patient logistics and cross-border clinical transfers demonstrates strong dedication to quality patient navigation.\n\n"
            "Naturwell Healthcare coordinates trusted healthcare access in Türkiye, assisting international B2B facilitators with dedicated referral pathways and professional healthcare facilitation.\n\n"
            "We would welcome exploring a collaborative referral partnership to support your patient intake with reliable clinical coordination and transparent communication in Türkiye.\n\n"
            "Would a brief 15-minute introductory conversation next week be suitable to explore potential synergies for your team?\n\n"
            "Kind regards,\n\n"
            "Naturwell Healthcare Team\n"
            "Partner Relations & Clinical Coordination\n"
            "info@naturwell.com.tr"
        ),
    ),
    PilotPartnerTemplate(
        match_keyword="inaya",
        subject_templates=(
            "B2B Healthcare Travel Partnership — {company_name} & Naturwell Healthcare",
            "Cross-Border Concierge Coordination: {company_name}",
            "Collaborative Patient Referral Framework — {company_name}",
        ),
        body_template=(
            "Hello {name},\n\n"
            "We are contacting you having noted {company_name}'s specialized healthcare concierge model and cross-border patient facilitation connecting European patients with specialized medical centers.\n\n"
            "Your dedicated zorgbemiddeling approach and patient-centered intake provide an excellent foundation for structured overseas care pathways.\n\n"
            "Naturwell Healthcare coordinates professional healthcare access in Türkiye, supporting European B2B health tourism partners with dedicated referral pathways and professional healthcare facilitation.\n\n"
            "We are reaching out to explore a referral partnership that can complement your existing European network with reliable, structured healthcare pathways in Türkiye.\n\n"
            "Would a brief 15-minute introductory call next week be convenient to discuss potential referral collaboration?\n\n"
            "Kind regards,\n\n"
            "Naturwell Healthcare Team\n"
            "Partner Relations & Clinical Coordination\n"
            "info@naturwell.com.tr"
        ),
    ),
    PilotPartnerTemplate(
        match_keyword="pegasus",
        subject_templates=(
            "GCC-to-Türkiye Patient Referral Collaboration — {company_name} & Naturwell",
            "Pediatric & Clinical Referral Alignment: {company_name}",
            "Partnership Inquiry: Cross-Border Patient Pathways — {company_name}",
        ),
        body_template=(
            "Hello {name},\n\n"
            "We are reaching out having reviewed {company_name}'s dedicated role as an international patient facilitator connecting GCC patients with specialized healthcare networks in Türkiye.\n\n"
            "Your structured patient coordination and focus on high-demand cross-border medical pathways reflect a strong commitment to seamless regional patient mobility.\n\n"
            "Naturwell Healthcare coordinates trusted clinical access in Türkiye, assisting international referral partners with dedicated referral pathways and professional healthcare facilitation.\n\n"
            "We would welcome discussing a collaborative B2B referral framework that strengthens your patient pathways with dependable clinical liaison and transparent coordination in Istanbul.\n\n"
            "Would you be open to a brief 15-minute introductory call next week to discuss mutual opportunities?\n\n"
            "Kind regards,\n\n"
            "Naturwell Healthcare Team\n"
            "Partner Relations & Clinical Coordination\n"
            "info@naturwell.com.tr"
        ),
    ),
)


def _load_pilot_partner_templates(raw_json: str | None) -> tuple[PilotPartnerTemplate, ...]:
    """Load configured pilot partner outreach templates or fall back to defaults."""
    if raw_json is None or not raw_json.strip():
        return DEFAULT_PILOT_PARTNER_TEMPLATES
    try:
        parsed = json.loads(raw_json)
    except json.JSONDecodeError as exc:
        raise ValueError("PILOT_PARTNER_TEMPLATES_JSON must be valid JSON.") from exc
    if not isinstance(parsed, list):
        raise ValueError("PILOT_PARTNER_TEMPLATES_JSON must be a JSON array.")
    templates: list[PilotPartnerTemplate] = []
    for item in parsed:
        if not isinstance(item, dict):
            raise ValueError("Each pilot partner template entry must be a JSON object.")
        match_keyword = item.get("match_keyword")
        subject_templates = item.get("subject_templates")
        body_template = item.get("body_template")
        if not isinstance(match_keyword, str) or not match_keyword.strip():
            raise ValueError("Each pilot partner template requires a non-empty match_keyword string.")
        if (
            not isinstance(subject_templates, list)
            or not subject_templates
            or not all(isinstance(s, str) and s.strip() for s in subject_templates)
        ):
            raise ValueError("Each pilot partner template requires non-empty subject_templates strings.")
        if not isinstance(body_template, str) or not body_template.strip():
            raise ValueError("Each pilot partner template requires a non-empty body_template string.")
        templates.append(
            PilotPartnerTemplate(
                match_keyword=match_keyword.strip(),
                subject_templates=tuple(subject_templates),
                body_template=body_template,
            )
        )
    return tuple(templates)


@dataclass(frozen=True)
class Settings:
    database_path: str = "data/naturwell.db"
    test_mode: bool = True
    require_human_approval: bool = True
    outreach_execution_enabled: bool = False
    outreach_send_kill_switch: bool = True
    # Live e-mails allowed in any rolling 24 hours, across all campaigns (0 = none).
    # Keeps a new sender domain below spam-filter thresholds while it warms up.
    max_live_sends_per_day: int = 30
    hostinger_email: str = "info@naturwell.com.tr"
    hostinger_email_password: str = ""
    # Dedicated bounce mailbox: used as the SMTP envelope sender (Return-Path)
    # so DSNs land there, and read over IMAPS by naturwell.bounces. Empty = off.
    bounce_email: str = ""
    bounce_email_password: str = ""
    bounce_imap_host: str = "imap.hostinger.com"
    bounce_imap_port: int = 993
    smtp_host: str = "smtp.hostinger.com"
    smtp_port: int = 465
    email_from_name: str = "Naturwell Healthcare"
    test_recipient: str = ""
    # Opt-out links: public HTTPS base URL of this service and the HMAC secret
    # that signs per-recipient unsubscribe tokens. Without them, mails still
    # carry a mailto: List-Unsubscribe and a reply-to-unsubscribe footer.
    public_base_url: str = ""
    unsubscribe_secret: str = ""

    # Phase 2B Live Discovery Settings (Controlled, SSRF-safe defaults)
    discovery_user_agent: str = "NaturwellOutreachBot/2.0 (+https://naturwell.com.tr/bot; bot@naturwell.com.tr)"
    discovery_request_timeout: float = 10.0
    discovery_max_pages_per_site: int = 3
    discovery_rate_limit_delay: float = 1.5
    discovery_max_candidates_per_run: int = 20
    discovery_adapter_default: str = "mock"

    # Phase 3.5 Live Search Provider & Pilot Settings
    search_provider: str = "mock"
    search_api_key: str = ""
    search_api_url: str = ""
    search_timeout: float = 10.0
    live_discovery_pilot: bool = False
    max_queries_per_run: int = 5
    max_results_per_query: int = 10

    # Phase 4.3 AI Outreach Intelligence Settings
    ai_provider: str = "mock"
    ai_model: str = "naturwell-outreach-v1"
    ai_prompt_version: str = "v1"
    ai_api_key: str = ""
    ai_api_url: str = ""
    max_ai_generations_per_draft: int = 5
    max_ai_generations_per_campaign: int = 50
    max_ai_input_chars: int = 4000
    max_ai_output_chars: int = 2000

    # Phase 5.0 Production Hardening & Operational Limits
    rate_limit_api_per_minute: int = 10000
    rate_limit_discovery_per_hour: int = 10000
    rate_limit_ai_per_minute: int = 10000
    rate_limit_simulation_per_minute: int = 10000
    rate_limit_campaign_batch: int = 10000

    # Phase 5.1 Controlled External Provider Integration & Gateways
    external_provider_mode: bool = False
    ai_provider_enabled: bool = False
    search_provider_enabled: bool = False
    ai_provider_timeout: float = 15.0
    search_provider_timeout: float = 10.0
    ai_max_retries: int = 2
    search_max_retries: int = 2
    ai_circuit_breaker_threshold: int = 3
    search_circuit_breaker_threshold: int = 3
    ai_circuit_breaker_cooldown: float = 30.0
    search_circuit_breaker_cooldown: float = 30.0
    ai_fallback_to_mock: bool = False
    search_fallback_to_mock: bool = False

    # Phase 5.2 Controlled Live AI & Search Pilot Controls
    live_ai_pilot_enabled: bool = False
    live_search_pilot_enabled: bool = False
    ai_provider_base_url: str = ""
    ai_max_output_tokens: int = 1000
    run_live_provider_tests: bool = False

    # Pilot Partner Outreach Templates (configurable replacement for hardcoded partner branches)
    pilot_partner_templates: tuple[PilotPartnerTemplate, ...] = DEFAULT_PILOT_PARTNER_TEMPLATES

    # Auth Token & API Key Controls (R2)
    auth_signing_secret: str = ""
    admin_api_key: str = ""
    operator_api_key: str = ""
    reviewer_api_key: str = ""
    viewer_api_key: str = ""

    @property
    def from_address(self) -> str:
        return f"{self.email_from_name} <{self.hostinger_email}>"

    def validate(self) -> None:
        """Validate startup configuration and limits. Fails fast on invalid configuration."""
        if not self.database_path or not self.database_path.strip():
            raise ValueError("DATABASE_PATH must be a non-empty string.")

        if self.discovery_request_timeout <= 0:
            raise ValueError("DISCOVERY_REQUEST_TIMEOUT must be positive.")
        if self.discovery_max_pages_per_site <= 0:
            raise ValueError("DISCOVERY_MAX_PAGES_PER_SITE must be positive.")
        if self.discovery_rate_limit_delay < 0:
            raise ValueError("DISCOVERY_RATE_LIMIT_DELAY cannot be negative.")
        if self.discovery_max_candidates_per_run <= 0:
            raise ValueError("DISCOVERY_MAX_CANDIDATES_PER_RUN must be positive.")

        if self.search_timeout <= 0:
            raise ValueError("SEARCH_TIMEOUT must be positive.")
        if self.max_queries_per_run <= 0:
            raise ValueError("MAX_QUERIES_PER_RUN must be positive.")
        if self.max_results_per_query <= 0:
            raise ValueError("MAX_RESULTS_PER_QUERY must be positive.")

        if self.max_ai_generations_per_draft <= 0:
            raise ValueError("MAX_AI_GENERATIONS_PER_DRAFT must be positive.")
        if self.max_ai_generations_per_campaign <= 0:
            raise ValueError("MAX_AI_GENERATIONS_PER_CAMPAIGN must be positive.")
        if self.max_ai_input_chars <= 0:
            raise ValueError("MAX_AI_INPUT_CHARS must be positive.")
        if self.max_ai_output_chars <= 0:
            raise ValueError("MAX_AI_OUTPUT_CHARS must be positive.")

        if self.rate_limit_api_per_minute <= 0:
            raise ValueError("RATE_LIMIT_API_PER_MINUTE must be positive.")
        if self.rate_limit_discovery_per_hour <= 0:
            raise ValueError("RATE_LIMIT_DISCOVERY_PER_HOUR must be positive.")
        if self.rate_limit_ai_per_minute <= 0:
            raise ValueError("RATE_LIMIT_AI_PER_MINUTE must be positive.")
        if self.rate_limit_simulation_per_minute <= 0:
            raise ValueError("RATE_LIMIT_SIMULATION_PER_MINUTE must be positive.")
        if self.rate_limit_campaign_batch <= 0:
            raise ValueError("RATE_LIMIT_CAMPAIGN_BATCH must be positive.")

        # Phase 5.1 Provider Gateway Validation
        if self.ai_provider_timeout <= 0:
            raise ValueError("AI_PROVIDER_TIMEOUT must be positive.")
        if self.search_provider_timeout <= 0:
            raise ValueError("SEARCH_PROVIDER_TIMEOUT must be positive.")
        if self.ai_max_retries < 0 or self.ai_max_retries > 5:
            raise ValueError("AI_MAX_RETRIES must be between 0 and 5.")
        if self.search_max_retries < 0 or self.search_max_retries > 5:
            raise ValueError("SEARCH_MAX_RETRIES must be between 0 and 5.")
        if self.ai_circuit_breaker_threshold <= 0:
            raise ValueError("AI_CIRCUIT_BREAKER_THRESHOLD must be positive.")
        if self.search_circuit_breaker_threshold <= 0:
            raise ValueError("SEARCH_CIRCUIT_BREAKER_THRESHOLD must be positive.")
        if self.ai_circuit_breaker_cooldown <= 0:
            raise ValueError("AI_CIRCUIT_BREAKER_COOLDOWN must be positive.")
        if self.search_circuit_breaker_cooldown <= 0:
            raise ValueError("SEARCH_CIRCUIT_BREAKER_COOLDOWN must be positive.")

        # Phase 5.2 Live Pilot Validation
        if self.ai_max_output_tokens <= 0:
            raise ValueError("AI_MAX_OUTPUT_TOKENS must be positive.")

        for template in self.pilot_partner_templates:
            if not template.match_keyword or not template.match_keyword.strip():
                raise ValueError("PILOT_PARTNER_TEMPLATES entries must have non-empty match_keyword.")
            if not template.subject_templates or any(not s.strip() for s in template.subject_templates):
                raise ValueError("PILOT_PARTNER_TEMPLATES entries must have non-empty subject_templates.")
            if not template.body_template or not template.body_template.strip():
                raise ValueError("PILOT_PARTNER_TEMPLATES entries must have non-empty body_template.")

    def safe_dict(self) -> dict[str, Any]:
        """
        Return safe non-secret configuration metadata for operational introspection.
        Strictly excludes passwords, API keys, and connection credentials.
        """
        return {
            "database_path": self.database_path,
            "test_mode": self.test_mode,
            "require_human_approval": self.require_human_approval,
            "outreach_execution_enabled": self.outreach_execution_enabled,
            "outreach_send_kill_switch": self.outreach_send_kill_switch,
            "max_live_sends_per_day": self.max_live_sends_per_day,
            "hostinger_email": self.hostinger_email,
            "bounce_email": self.bounce_email,
            "bounce_processing_configured": bool(self.bounce_email and self.bounce_email_password),
            "smtp_host": self.smtp_host,
            "smtp_port": self.smtp_port,
            "email_from_name": self.email_from_name,
            "test_recipient_configured": bool(self.test_recipient),
            "public_base_url": self.public_base_url,
            "unsubscribe_link_configured": bool(self.public_base_url and self.unsubscribe_secret),
            "discovery_user_agent": self.discovery_user_agent,
            "discovery_request_timeout": self.discovery_request_timeout,
            "discovery_max_pages_per_site": self.discovery_max_pages_per_site,
            "discovery_rate_limit_delay": self.discovery_rate_limit_delay,
            "discovery_max_candidates_per_run": self.discovery_max_candidates_per_run,
            "discovery_adapter_default": self.discovery_adapter_default,
            "search_provider": self.search_provider,
            "search_timeout": self.search_timeout,
            "live_discovery_pilot": self.live_discovery_pilot,
            "max_queries_per_run": self.max_queries_per_run,
            "max_results_per_query": self.max_results_per_query,
            "ai_provider": self.ai_provider,
            "ai_model": self.ai_model,
            "ai_prompt_version": self.ai_prompt_version,
            "max_ai_generations_per_draft": self.max_ai_generations_per_draft,
            "max_ai_generations_per_campaign": self.max_ai_generations_per_campaign,
            "max_ai_input_chars": self.max_ai_input_chars,
            "max_ai_output_chars": self.max_ai_output_chars,
            "rate_limit_api_per_minute": self.rate_limit_api_per_minute,
            "rate_limit_discovery_per_hour": self.rate_limit_discovery_per_hour,
            "rate_limit_ai_per_minute": self.rate_limit_ai_per_minute,
            "rate_limit_simulation_per_minute": self.rate_limit_simulation_per_minute,
            "rate_limit_campaign_batch": self.rate_limit_campaign_batch,
            "external_provider_mode": self.external_provider_mode,
            "ai_provider_enabled": self.ai_provider_enabled,
            "search_provider_enabled": self.search_provider_enabled,
            "ai_provider_timeout": self.ai_provider_timeout,
            "search_provider_timeout": self.search_provider_timeout,
            "ai_max_retries": self.ai_max_retries,
            "search_max_retries": self.search_max_retries,
            "ai_circuit_breaker_threshold": self.ai_circuit_breaker_threshold,
            "search_circuit_breaker_threshold": self.search_circuit_breaker_threshold,
            "ai_circuit_breaker_cooldown": self.ai_circuit_breaker_cooldown,
            "search_circuit_breaker_cooldown": self.search_circuit_breaker_cooldown,
            "ai_fallback_to_mock": self.ai_fallback_to_mock,
            "search_fallback_to_mock": self.search_fallback_to_mock,
            "live_ai_pilot_enabled": self.live_ai_pilot_enabled,
            "live_search_pilot_enabled": self.live_search_pilot_enabled,
            "ai_max_output_tokens": self.ai_max_output_tokens,
            "run_live_provider_tests": self.run_live_provider_tests,
            "pilot_partner_template_keywords": [t.match_keyword for t in self.pilot_partner_templates],
            "auth_tokens_configured": bool(
                self.auth_signing_secret
                or self.admin_api_key
                or self.operator_api_key
                or self.reviewer_api_key
                or self.viewer_api_key
            ),
        }

    @classmethod
    def from_environment(cls) -> "Settings":
        _load_dotenv()
        settings = cls(
            database_path=os.getenv("DATABASE_PATH", "data/naturwell.db"),
            test_mode=_bool("TEST_MODE", True),
            require_human_approval=_bool("REQUIRE_HUMAN_APPROVAL", True),
            outreach_execution_enabled=_bool("OUTREACH_EXECUTION_ENABLED", False),
            outreach_send_kill_switch=_bool("OUTREACH_SEND_KILL_SWITCH", True),
            max_live_sends_per_day=max(0, int(os.getenv("MAX_LIVE_SENDS_PER_DAY", "30") or "30")),
            hostinger_email=os.getenv("HOSTINGER_EMAIL", "info@naturwell.com.tr"),
            hostinger_email_password=os.getenv("HOSTINGER_EMAIL_PASSWORD", ""),
            bounce_email=os.getenv("BOUNCE_EMAIL", "").strip(),
            bounce_email_password=os.getenv("BOUNCE_EMAIL_PASSWORD", ""),
            bounce_imap_host=os.getenv("BOUNCE_IMAP_HOST", "imap.hostinger.com").strip(),
            bounce_imap_port=int(os.getenv("BOUNCE_IMAP_PORT", "993") or "993"),
            smtp_host=os.getenv("HOSTINGER_SMTP_HOST") or os.getenv("SMTP_HOST", "smtp.hostinger.com"),
            smtp_port=int(os.getenv("HOSTINGER_SMTP_PORT") or os.getenv("SMTP_PORT", "465")),
            email_from_name=os.getenv("EMAIL_FROM_NAME", "Naturwell Healthcare"),
            test_recipient=os.getenv("TEST_RECIPIENT", ""),
            public_base_url=os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/"),
            unsubscribe_secret=(
                os.getenv("UNSUBSCRIBE_SECRET")
                or os.getenv("NATURWELL_AUTH_SIGNING_SECRET")
                or os.getenv("AUTH_SECRET_KEY")
                or ""
            ).strip(),
            discovery_user_agent=os.getenv(
                "DISCOVERY_USER_AGENT",
                "NaturwellOutreachBot/2.0 (+https://naturwell.com.tr/bot; bot@naturwell.com.tr)",
            ),
            discovery_request_timeout=float(os.getenv("DISCOVERY_REQUEST_TIMEOUT", "10.0")),
            discovery_max_pages_per_site=int(os.getenv("DISCOVERY_MAX_PAGES_PER_SITE", "3")),
            discovery_rate_limit_delay=float(os.getenv("DISCOVERY_RATE_LIMIT_DELAY", "1.5")),
            discovery_max_candidates_per_run=int(os.getenv("DISCOVERY_MAX_CANDIDATES_PER_RUN", "20")),
            discovery_adapter_default=os.getenv("DISCOVERY_ADAPTER_DEFAULT", "mock"),
            search_provider=os.getenv("SEARCH_PROVIDER", "mock"),
            search_api_key=os.getenv("NATURWELL_SEARCH_API_KEY", ""),
            search_api_url=os.getenv("SEARCH_API_URL", ""),
            search_timeout=float(os.getenv("SEARCH_TIMEOUT", "10.0")),
            live_discovery_pilot=_bool("LIVE_DISCOVERY_PILOT", False),
            max_queries_per_run=int(os.getenv("MAX_QUERIES_PER_RUN", "5")),
            max_results_per_query=int(os.getenv("MAX_RESULTS_PER_QUERY", "10")),
            ai_provider=os.getenv("AI_PROVIDER", "mock"),
            ai_model=os.getenv("AI_MODEL", "naturwell-outreach-v1"),
            ai_prompt_version=os.getenv("AI_PROMPT_VERSION", "v1"),
            ai_api_key=os.getenv("NATURWELL_AI_API_KEY", ""),
            ai_api_url=os.getenv("AI_API_URL", ""),
            max_ai_generations_per_draft=int(os.getenv("MAX_AI_GENERATIONS_PER_DRAFT", "5")),
            max_ai_generations_per_campaign=int(os.getenv("MAX_AI_GENERATIONS_PER_CAMPAIGN", "50")),
            max_ai_input_chars=int(os.getenv("MAX_AI_INPUT_CHARS", "4000")),
            max_ai_output_chars=int(os.getenv("MAX_AI_OUTPUT_CHARS", "2000")),
            rate_limit_api_per_minute=int(os.getenv("RATE_LIMIT_API_PER_MINUTE", "10000" if _bool("TEST_MODE", True) else "60")),
            rate_limit_discovery_per_hour=int(os.getenv("RATE_LIMIT_DISCOVERY_PER_HOUR", "10000" if _bool("TEST_MODE", True) else "10")),
            rate_limit_ai_per_minute=int(os.getenv("RATE_LIMIT_AI_PER_MINUTE", "10000" if _bool("TEST_MODE", True) else "5")),
            rate_limit_simulation_per_minute=int(os.getenv("RATE_LIMIT_SIMULATION_PER_MINUTE", "10000" if _bool("TEST_MODE", True) else "30")),
            rate_limit_campaign_batch=int(os.getenv("RATE_LIMIT_CAMPAIGN_BATCH", "10000" if _bool("TEST_MODE", True) else "50")),
            # Phase 5.1 environment variables
            external_provider_mode=_bool("EXTERNAL_PROVIDER_MODE", False),
            ai_provider_enabled=_bool("AI_PROVIDER_ENABLED", False),
            search_provider_enabled=_bool("SEARCH_PROVIDER_ENABLED", False),
            ai_provider_timeout=float(os.getenv("AI_PROVIDER_TIMEOUT", "15.0")),
            search_provider_timeout=float(os.getenv("SEARCH_PROVIDER_TIMEOUT", "10.0")),
            ai_max_retries=int(os.getenv("AI_MAX_RETRIES", "2")),
            search_max_retries=int(os.getenv("SEARCH_MAX_RETRIES", "2")),
            ai_circuit_breaker_threshold=int(os.getenv("AI_CIRCUIT_BREAKER_THRESHOLD", "3")),
            search_circuit_breaker_threshold=int(os.getenv("SEARCH_CIRCUIT_BREAKER_THRESHOLD", "3")),
            ai_circuit_breaker_cooldown=float(os.getenv("AI_CIRCUIT_BREAKER_COOLDOWN", "30.0")),
            search_circuit_breaker_cooldown=float(os.getenv("SEARCH_CIRCUIT_BREAKER_COOLDOWN", "30.0")),
            ai_fallback_to_mock=_bool("AI_FALLBACK_TO_MOCK", False),
            search_fallback_to_mock=_bool("SEARCH_FALLBACK_TO_MOCK", False),
            # Phase 5.2 live pilot environment variables
            live_ai_pilot_enabled=_bool("LIVE_AI_PILOT_ENABLED", False),
            live_search_pilot_enabled=_bool("LIVE_SEARCH_PILOT_ENABLED", False),
            ai_provider_base_url=os.getenv("AI_PROVIDER_BASE_URL", ""),
            ai_max_output_tokens=int(os.getenv("AI_MAX_OUTPUT_TOKENS", "1000")),
            run_live_provider_tests=_bool("RUN_LIVE_PROVIDER_TESTS", False),
            pilot_partner_templates=_load_pilot_partner_templates(os.getenv("PILOT_PARTNER_TEMPLATES_JSON")),
            auth_signing_secret=os.getenv("NATURWELL_AUTH_SIGNING_SECRET") or os.getenv("AUTH_SECRET_KEY", ""),
            admin_api_key=os.getenv("NATURWELL_ADMIN_API_KEY") or os.getenv("API_KEY_ADMIN", ""),
            operator_api_key=os.getenv("NATURWELL_OPERATOR_API_KEY") or os.getenv("API_KEY_OPERATOR", ""),
            reviewer_api_key=os.getenv("NATURWELL_REVIEWER_API_KEY") or os.getenv("API_KEY_REVIEWER", ""),
            viewer_api_key=os.getenv("NATURWELL_VIEWER_API_KEY") or os.getenv("API_KEY_VIEWER", ""),
        )
        settings.validate()
        return settings
