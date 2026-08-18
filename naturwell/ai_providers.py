from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable

from .ai_validation import validate_generated_draft
from .config import Settings
from .logging import redact_sensitive_data
from .models import Evidence, ValidationResult
from .provider_gateway import (
    AIProviderGateway,
    ProviderErrorCode,
    ProviderException,
    ProviderHealth,
    registry,
)

OUTREACH_PROMPT_VERSION = "v1"

PROMPT_SYSTEM_INSTRUCTIONS = """You are Naturwell Healthcare's evidence-grounded B2B outreach assistant.
Your goal is to generate personalized, polite, and professional B2B outreach emails for international healthcare partners.
CRITICAL SAFETY RULE: You must ONLY use facts present in the provided VERIFIED EVIDENCE.
You must NEVER invent person names, company details, bed counts, success percentages, certifications, ISO accreditations, or partnership agreements."""


@dataclass(frozen=True)
class AIGenerationRequest:
    draft_id: str
    campaign_id: str
    recipient_id: str
    lead_id: str
    lead: Any
    campaign: Any
    verified_evidence: list[Evidence] = field(default_factory=list)
    search_context: str | None = None
    qualification_rationale: list[str] = field(default_factory=list)
    preferred_language: str = "de"
    test_hallucination: str | None = None  # For deterministic test scenarios (e.g. 'unsupported_person')


@dataclass(frozen=True)
class AIGenerationResult:
    provider: str
    model: str
    prompt_version: str
    subject_variants: list[str]
    body_text: str
    personalization_context: dict[str, Any]
    evidence_references: list[str]
    confidence_score: float
    validation_result: ValidationResult
    status: str = "success"
    error_message: str | None = None


class AIOutreachProvider(ABC):
    """Abstract interface for AI Outreach Intelligence Providers."""

    @abstractmethod
    def generate_outreach(self, request: AIGenerationRequest) -> AIGenerationResult:
        """Generate evidence-grounded outreach draft."""
        raise NotImplementedError

    @abstractmethod
    def health(self) -> ProviderHealth:
        """Return provider health status."""
        raise NotImplementedError


def _get_field(obj: Any, field_name: str, default: Any = None) -> Any:
    """Safely extract field from dict, sqlite3.Row, or object."""
    if hasattr(obj, "__getitem__"):
        try:
            val = obj[field_name]
            return val if val is not None else default
        except (KeyError, IndexError, TypeError):
            pass
    if hasattr(obj, field_name):
        val = getattr(obj, field_name)
        return val if val is not None else default
    return default


class MockAIOutreachProvider(AIOutreachProvider):
    """
    Deterministic, offline-safe Mock AI Provider.
    Generates 3 subject variants and body text strictly grounded in verified evidence.
    """

    def __init__(self, model_name: str = "naturwell-outreach-v1"):
        self.model_name = model_name

    def health(self) -> ProviderHealth:
        return ProviderHealth(
            provider="mock",
            category="ai",
            enabled=True,
            configured=True,
            available=True,
            state="healthy",
            circuit_state="CLOSED",
        )

    def generate_outreach(self, request: AIGenerationRequest) -> AIGenerationResult:
        lead = request.lead
        company_name = _get_field(lead, "company_name", "Partner").strip()
        contact_name = _get_field(lead, "contact_name")
        contact_name = contact_name.strip() if contact_name else None
        sector = _get_field(lead, "sector", "Healthcare").strip()
        market = _get_field(lead, "market", "DE").strip()
        language = (request.preferred_language or "de").lower().strip()

        evidence_list = request.verified_evidence
        evidence_excerpts = [ev.excerpt.strip() for ev in evidence_list if ev.excerpt]
        evidence_references = [ev.source_url.strip() for ev in evidence_list if ev.source_url]
        primary_evidence = evidence_excerpts[0] if evidence_excerpts else sector

        # Determine salutation addressee
        salutation_name = contact_name if contact_name else "Team"

        # Handle deterministic test hallucination injection
        injected_hallucination_text = ""
        if request.test_hallucination in ("unsupported_person", "unsupported_persons"):
            salutation_name = "Dr. Alexander Unverified"
        elif request.test_hallucination in ("unsupported_metric", "unsupported_metrics"):
            injected_hallucination_text = " Wir garantieren Ihnen eine Erfolgsquote von 99% und 5000 Patienten pro Jahr."
        elif request.test_hallucination in ("unsupported_credential", "unsupported_credentials"):
            injected_hallucination_text = " Unsere Partnerkliniken sind nach ISO 9001 und JCI zertifiziert und wurden mit dem Gold Award ausgezeichnet."
        elif request.test_hallucination in ("unsupported_partnership", "unsupported_partnerships"):
            injected_hallucination_text = " Wir sind der offizielle exklusive Partner der Charité Berlin."

        # Multilingual generation
        if language == "de":
            subject_variants = [
                f"Mögliche Zusammenarbeit: Naturwell & {company_name}",
                f"Anfrage zur Zusammenarbeit im Gesundheitstourismus",
                f"{company_name} und strukturierte Behandlungsoptionen in Türkiye",
            ]
            body_text = (
                f"Guten Tag {salutation_name},\n\n"
                f"wir sind auf {company_name} aufmerksam geworden, da Ihre Website öffentlich '{primary_evidence}' hervorhebt. "
                "Naturwell Healthcare unterstützt internationale B2B-Partner bei der Orientierung zu strukturierten Behandlungsangeboten in Türkiye. "
                f"Türkiye bietet durch seine etablierte medizinische Infrastruktur verlässliche Optionen für internationale Patienten und Partner.{injected_hallucination_text}\n\n"
                "Wäre ein unverbindliches 20-minütiges Kennenlerngespräch sinnvoll, um zu prüfen, ob eine Kooperation für Ihr Angebot relevant sein könnte?\n\n"
                "Freundliche Grüße\n"
                "Naturwell Healthcare\n"
                "info@naturwell.com.tr"
            )
        elif language == "tr":
            subject_variants = [
                f"İş Birliği Fırsatı: Naturwell & {company_name}",
                f"Sağlık Turizminde İş Ortaklığı Değerlendirmesi",
                f"Naturwell Healthcare ve {company_name} Tanışma",
            ]
            body_text = (
                f"Merhaba {salutation_name},\n\n"
                f"Web sitenizde yer alan '{primary_evidence}' odaklı çalışmalarınızı ilgiyle inceledik. "
                "Naturwell Healthcare olarak uluslararası B2B iş ortaklarımıza Türkiye'deki sağlık hizmetleri süreçlerinde güvenilir koordinasyon ve danışmanlık sağlıyoruz."
                f"{injected_hallucination_text}\n\n"
                "Hizmetlerimiz ve potansiyel iş birliği olanaklarını değerlendirmek üzere 20 dakikalık kısa bir tanışma toplantısı gerçekleştirmek ister misiniz?\n\n"
                "Saygılarımızla,\n"
                "Naturwell Healthcare\n"
                "info@naturwell.com.tr"
            )
        else:
            subject_variants = [
                f"Potential collaboration: Naturwell & {company_name}",
                "Exploring healthcare travel cooperation",
                "A short introduction from Naturwell Healthcare",
            ]
            body_text = (
                f"Hello {salutation_name},\n\n"
                f"we noticed {company_name} because your public presence highlights '{primary_evidence}'. "
                "Naturwell Healthcare supports international B2B partners exploring structured treatment options in Türkiye, a well-connected and established medical destination."
                f"{injected_hallucination_text}\n\n"
                "Would a no-obligation 20-minute introductory call be useful to see whether an exchange could be relevant to your offering?\n\n"
                "Kind regards,\n"
                "Naturwell Healthcare\n"
                "info@naturwell.com.tr"
            )

        # Build strictly separated Personalization Context
        personalization_context = {
            "VERIFIED_FACTS": evidence_excerpts,
            "SEARCH_CONTEXT": request.search_context or f"Targeted {market} healthcare partner query",
            "QUALIFICATION_RATIONALE": request.qualification_rationale,
            "GENERATED_INFERENCE": f"Strong alignment between Naturwell's Türkiye medical coordination and {company_name}'s focus on '{primary_evidence}'",
            "sector": sector,
            "market": market,
            "language": language,
            "prompt_version": OUTREACH_PROMPT_VERSION,
        }

        # Deterministic Hallucination Guard Validation
        val_res = validate_generated_draft(
            subject=subject_variants[0],
            body_text=body_text,
            verified_evidence=evidence_list,
            lead=lead,
            campaign=request.campaign,
        )

        return AIGenerationResult(
            provider="mock",
            model=self.model_name,
            prompt_version=OUTREACH_PROMPT_VERSION,
            subject_variants=subject_variants,
            body_text=body_text,
            personalization_context=personalization_context,
            evidence_references=evidence_references,
            confidence_score=val_res.confidence_score,
            validation_result=val_res,
            status="success" if val_res.is_valid else "needs_review",
            error_message="Validation issues detected in generated copy" if not val_res.is_valid else None,
        )


class OpenAICompatibleAIProvider(AIOutreachProvider):
    """
    Standard OpenAI-compatible JSON Chat Completion Provider Adapter.
    Communicates via standard HTTP endpoint with pluggable transport for safe hermetic test execution.
    """

    def __init__(
        self,
        api_key: str,
        api_url: str = "https://api.openai.com/v1/chat/completions",
        model_name: str = "gpt-4o-mini",
        timeout: float = 15.0,
        transport: Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]] | None = None,
    ):
        self.api_key = api_key
        self.api_url = api_url or "https://api.openai.com/v1/chat/completions"
        self.model_name = model_name
        self.timeout = timeout
        self.transport = transport

    def health(self) -> ProviderHealth:
        is_configured = bool(self.api_key and self.api_key.strip())
        return ProviderHealth(
            provider="openai",
            category="ai",
            enabled=True,
            configured=is_configured,
            available=is_configured,
            state="healthy" if is_configured else "failed",
            circuit_state="CLOSED",
        )

    def generate_outreach(self, request: AIGenerationRequest) -> AIGenerationResult:
        lead = request.lead
        company_name = _get_field(lead, "company_name", "Partner").strip()
        contact_name = _get_field(lead, "contact_name")
        contact_name = contact_name.strip() if contact_name else None
        sector = _get_field(lead, "sector", "Healthcare").strip()
        market = _get_field(lead, "market", "DE").strip()
        language = (request.preferred_language or "de").lower().strip()

        evidence_list = request.verified_evidence
        evidence_excerpts = [ev.excerpt.strip() for ev in evidence_list if ev.excerpt]
        evidence_references = [ev.source_url.strip() for ev in evidence_list if ev.source_url]

        prompt_user = {
            "company_name": company_name,
            "contact_name": contact_name,
            "market": market,
            "sector": sector,
            "language": language,
            "verified_facts": evidence_excerpts,
            "search_context": request.search_context,
            "instruction": "Respond in JSON format: {'subject_variants': ['s1', 's2', 's3'], 'body_text': '...'}",
        }

        payload = {
            "model": self.model_name,
            "messages": [
                {"role": "system", "content": PROMPT_SYSTEM_INSTRUCTIONS},
                {"role": "user", "content": json.dumps(prompt_user, ensure_ascii=False)},
            ],
            "temperature": 0.2,
        }

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        body_bytes = json.dumps(payload).encode("utf-8")

        # Execute request through pluggable transport or urllib
        if self.transport:
            status_code, resp_bytes = self.transport(self.api_url, headers, body_bytes, self.timeout)
        else:
            req = urllib.request.Request(self.api_url, data=body_bytes, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    status_code = resp.status
                    resp_bytes = resp.read()
            except urllib.error.HTTPError as he:
                status_code = he.code
                resp_bytes = he.read()
            except urllib.error.URLError as ue:
                raise ProviderException(
                    code=ProviderErrorCode.PROVIDER_TIMEOUT if "timeout" in str(ue).lower() else ProviderErrorCode.PROVIDER_UNAVAILABLE,
                    message=f"Network error contacting AI provider: {ue.reason}",
                    status_code=504 if "timeout" in str(ue).lower() else 502,
                    retryable=True,
                )

        if status_code == 401 or status_code == 403:
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_AUTH_FAILED,
                message="AI Provider authentication failed. Please verify NATURWELL_AI_API_KEY.",
                status_code=401,
                retryable=False,
            )
        elif status_code == 429:
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_RATE_LIMITED,
                message="AI Provider rate limit exceeded.",
                status_code=429,
                retryable=True,
            )
        elif status_code >= 500:
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_UNAVAILABLE,
                message=f"AI Provider service error (HTTP {status_code}).",
                status_code=502,
                retryable=True,
            )
        elif status_code != 200:
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_INVALID_RESPONSE,
                message=f"AI Provider returned error status HTTP {status_code}.",
                status_code=502,
                retryable=False,
            )

        try:
            resp_data = json.loads(resp_bytes.decode("utf-8"))
            content_str = resp_data["choices"][0]["message"]["content"]
            # Parse inner JSON if model returned wrapped JSON
            if "{" in content_str and "}" in content_str:
                json_start = content_str.find("{")
                json_end = content_str.rfind("}") + 1
                parsed = json.loads(content_str[json_start:json_end])
                subject_variants = parsed.get("subject_variants", [f"Cooperation Inquiry: {company_name}"])
                body_text = parsed.get("body_text", content_str)
            else:
                subject_variants = [f"Cooperation Inquiry: {company_name}", "Partnership Evaluation", "Naturwell Healthcare"]
                body_text = content_str
        except Exception as parse_err:
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_INVALID_RESPONSE,
                message=f"Failed to parse AI provider response: {parse_err}",
                status_code=502,
                retryable=False,
            )

        personalization_context = {
            "VERIFIED_FACTS": evidence_excerpts,
            "SEARCH_CONTEXT": request.search_context or f"Targeted {market} healthcare partner query",
            "QUALIFICATION_RATIONALE": request.qualification_rationale,
            "GENERATED_INFERENCE": f"Generated via {self.model_name}",
            "sector": sector,
            "market": market,
            "language": language,
            "prompt_version": OUTREACH_PROMPT_VERSION,
        }

        # Deterministic Validator Guard MUST ALWAYS Run
        val_res = validate_generated_draft(
            subject=subject_variants[0] if subject_variants else "Outreach",
            body_text=body_text,
            verified_evidence=evidence_list,
            lead=lead,
            campaign=request.campaign,
        )

        return AIGenerationResult(
            provider="openai",
            model=self.model_name,
            prompt_version=OUTREACH_PROMPT_VERSION,
            subject_variants=subject_variants,
            body_text=body_text,
            personalization_context=personalization_context,
            evidence_references=evidence_references,
            confidence_score=val_res.confidence_score,
            validation_result=val_res,
            status="success" if val_res.is_valid else "needs_review",
            error_message="Validation issues detected in generated copy" if not val_res.is_valid else None,
        )


def register_standard_ai_providers(settings: Settings) -> None:
    """Register built-in mock and external AI providers in the centralized registry."""
    if not registry.get_ai_provider("mock"):
        mock_provider = MockAIOutreachProvider(model_name=settings.ai_model)
        registry.register_ai_provider("mock", mock_provider)

    if not registry.get_ai_provider("openai"):
        openai_provider = OpenAICompatibleAIProvider(
            api_key=settings.ai_api_key,
            api_url=settings.ai_api_url,
            model_name=settings.ai_model,
            timeout=settings.ai_provider_timeout,
        )
        registry.register_ai_provider("openai", openai_provider)
    if not registry.get_ai_provider("anthropic"):
        anthropic_provider = OpenAICompatibleAIProvider(
            api_key=settings.ai_api_key,
            api_url=settings.ai_api_url,
            model_name=settings.ai_model,
            timeout=settings.ai_provider_timeout,
        )
        registry.register_ai_provider("anthropic", anthropic_provider)


def get_ai_outreach_provider(settings: Settings, repo: Any | None = None) -> AIProviderGateway:
    """Factory creating AI Outreach Provider Gateway with registry registration."""
    register_standard_ai_providers(settings)
    return AIProviderGateway(settings=settings, repo=repo)
