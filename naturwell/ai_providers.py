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

# v2: used by the Claude adapter. Tells the model what it may say about Naturwell, so
# drafts introduce the company without inventing services. Keep NATURWELL FACTS true:
# the model treats them as verified.
CLAUDE_PROMPT_VERSION = "v2"

CLAUDE_SYSTEM_INSTRUCTIONS = """You write first-contact B2B emails on behalf of Naturwell Healthcare to international healthcare and medical travel companies.

NATURWELL FACTS (the only things you may say about Naturwell):
- Naturwell Healthcare is based in Bursa, Türkiye.
- It was founded and is managed by a specialist physician.
- It is looking for international B2B partners interested in treatment options in Türkiye.

RULES
- About the recipient, use only verified_facts. If a fact is not there, leave it out.
- Never invent or imply names, numbers, success rates, certifications, licences, awards, hospital names, existing partnerships, or services Naturwell offers.
- Write in the language given in "language", in natural business style, formal address.
- If contact_name is null, use a neutral formal greeting.
- Structure: one sentence on why you are writing to this company, one or two sentences on Naturwell that mention Türkiye, one closing question proposing a no-obligation 20-minute introductory call. Ask only that one question.
- body_text is at most 120 words including greeting and signature. No bullet points, no marketing superlatives.
- Subject lines are at most 60 characters.
- End body_text with a formal closing, then exactly these two lines:
Naturwell Healthcare
info@naturwell.com.tr

Return only valid JSON with double quotes: {"subject_variants": ["...", "...", "..."], "body_text": "..."}"""

ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_API_HOST = "api.anthropic.com"
ANTHROPIC_API_VERSION = "2023-06-01"
ANTHROPIC_KEY_PREFIX = "sk-ant-"
ANTHROPIC_DEFAULT_MODEL = "claude-haiku-5-5"
# Claude 5.5 models think by default and thinking counts towards max_tokens, so the
# general AI_MAX_OUTPUT_TOKENS default (1000) would cut answers off mid-JSON.
ANTHROPIC_MIN_OUTPUT_TOKENS = 4000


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
        if self.api_key.strip().startswith(ANTHROPIC_KEY_PREFIX):
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_NOT_CONFIGURED,
                message="NATURWELL_AI_API_KEY is a Claude key but AI_PROVIDER is openai. Set AI_PROVIDER=anthropic.",
                status_code=500,
                retryable=False,
            )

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


class AnthropicAIProvider(AIOutreachProvider):
    """
    Claude adapter for the Anthropic Messages API.
    The API key is only ever sent to api.anthropic.com over HTTPS.
    """

    def __init__(
        self,
        api_key: str,
        api_url: str = ANTHROPIC_API_URL,
        model_name: str = ANTHROPIC_DEFAULT_MODEL,
        timeout: float = 15.0,
        max_output_tokens: int = ANTHROPIC_MIN_OUTPUT_TOKENS,
        transport: Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]] | None = None,
    ):
        self.api_key = api_key
        self.api_url = api_url or ANTHROPIC_API_URL
        self.model_name = model_name
        self.timeout = timeout
        self.max_output_tokens = max(max_output_tokens, ANTHROPIC_MIN_OUTPUT_TOKENS)
        self.transport = transport

    def _configuration_error(self) -> str | None:
        if not self.api_key or not self.api_key.strip():
            return "NATURWELL_AI_API_KEY is not configured."
        try:
            parsed = urllib.parse.urlsplit(self.api_url)
            trusted = parsed.scheme == "https" and parsed.netloc.lower() == ANTHROPIC_API_HOST
        except ValueError:
            trusted = False
        if not trusted:
            return "AI_API_URL does not point to the Claude API. Leave AI_API_URL empty when AI_PROVIDER is anthropic."
        if not self.model_name.startswith("claude-"):
            return f"AI_MODEL is not a Claude model. Use {ANTHROPIC_DEFAULT_MODEL} when AI_PROVIDER is anthropic."
        return None

    def health(self) -> ProviderHealth:
        is_configured = self._configuration_error() is None
        return ProviderHealth(
            provider="anthropic",
            category="ai",
            enabled=True,
            configured=is_configured,
            available=is_configured,
            state="healthy" if is_configured else "failed",
            circuit_state="CLOSED",
        )

    def _post(self, payload: dict[str, Any]) -> bytes:
        headers = {
            "Content-Type": "application/json",
            "x-api-key": self.api_key.strip(),
            "anthropic-version": ANTHROPIC_API_VERSION,
        }
        body_bytes = json.dumps(payload).encode("utf-8")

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
            except (urllib.error.URLError, TimeoutError) as ue:
                timed_out = isinstance(ue, TimeoutError) or isinstance(getattr(ue, "reason", None), TimeoutError)
                raise ProviderException(
                    code=ProviderErrorCode.PROVIDER_TIMEOUT if timed_out else ProviderErrorCode.PROVIDER_UNAVAILABLE,
                    message="Claude API did not answer in time." if timed_out else "Network error contacting the Claude API.",
                    status_code=504 if timed_out else 502,
                    retryable=True,
                )

        if status_code == 200:
            return resp_bytes
        if status_code in (401, 403):
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_AUTH_FAILED,
                message="Claude API authentication failed. Please verify NATURWELL_AI_API_KEY.",
                status_code=401,
                retryable=False,
            )
        if status_code == 429:
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_RATE_LIMITED,
                message="Claude API rate limit or monthly spend cap reached.",
                status_code=429,
                retryable=True,
            )
        if status_code >= 500:
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_UNAVAILABLE,
                message=f"Claude API service error (HTTP {status_code}).",
                status_code=502,
                retryable=True,
            )
        hint = " Check credit balance and spend limits in the Claude Console." if status_code in (400, 402) else ""
        raise ProviderException(
            code=ProviderErrorCode.PROVIDER_INVALID_RESPONSE,
            message=f"Claude API rejected the request (HTTP {status_code}).{hint}",
            status_code=502,
            retryable=False,
        )

    @staticmethod
    def _parse_reply(resp_bytes: bytes) -> tuple[list[str], str]:
        """Return (subject_variants, body_text); anything incomplete raises instead of becoming a draft."""
        try:
            data = json.loads(resp_bytes.decode("utf-8"))
            if data["stop_reason"] != "end_turn":
                raise ValueError(f"stopped with {data['stop_reason']}")
            # Thinking blocks come before the text blocks and are not part of the answer.
            text = "".join(block["text"] for block in data["content"] if block["type"] == "text")
            parsed = json.loads(text[text.index("{") : text.rindex("}") + 1])
            subjects, body = parsed["subject_variants"], parsed["body_text"]
            if not isinstance(subjects, list) or not subjects or not all(isinstance(s, str) and s.strip() for s in subjects):
                raise ValueError("subject_variants is empty or not a list of texts")
            if not isinstance(body, str) or not body.strip():
                raise ValueError("body_text is empty")
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_INVALID_RESPONSE,
                message=f"Claude API returned an unusable answer: {err}",
                status_code=502,
                retryable=False,
            )
        return [s.strip() for s in subjects], body.strip()

    def generate_outreach(self, request: AIGenerationRequest) -> AIGenerationResult:
        config_error = self._configuration_error()
        if config_error:
            raise ProviderException(
                code=ProviderErrorCode.PROVIDER_NOT_CONFIGURED,
                message=config_error,
                status_code=500,
                retryable=False,
            )

        lead = request.lead
        contact_name = _get_field(lead, "contact_name")
        sector = _get_field(lead, "sector", "Healthcare").strip()
        market = _get_field(lead, "market", "DE").strip()
        language = (request.preferred_language or "de").lower().strip()
        evidence_list = request.verified_evidence
        evidence_excerpts = [ev.excerpt.strip() for ev in evidence_list if ev.excerpt]

        prompt_user = {
            "company_name": _get_field(lead, "company_name", "Partner").strip(),
            "contact_name": contact_name.strip() if contact_name else None,
            "market": market,
            "sector": sector,
            "language": language,
            "verified_facts": evidence_excerpts,
            "search_context": request.search_context,
            "instruction": "Respond in JSON format: {'subject_variants': ['s1', 's2', 's3'], 'body_text': '...'}",
        }
        # No temperature/top_p: Claude 5.5 models answer HTTP 400 to non-default values.
        resp_bytes = self._post(
            {
                "model": self.model_name,
                "max_tokens": self.max_output_tokens,
                "system": CLAUDE_SYSTEM_INSTRUCTIONS,
                "messages": [{"role": "user", "content": json.dumps(prompt_user, ensure_ascii=False)}],
            }
        )
        subject_variants, body_text = self._parse_reply(resp_bytes)

        # Deterministic Validator Guard MUST ALWAYS Run
        val_res = validate_generated_draft(
            subject=subject_variants[0],
            body_text=body_text,
            verified_evidence=evidence_list,
            lead=lead,
            campaign=request.campaign,
        )

        return AIGenerationResult(
            provider="anthropic",
            model=self.model_name,
            prompt_version=CLAUDE_PROMPT_VERSION,
            subject_variants=subject_variants,
            body_text=body_text,
            personalization_context={
                "VERIFIED_FACTS": evidence_excerpts,
                "SEARCH_CONTEXT": request.search_context or f"Targeted {market} healthcare partner query",
                "QUALIFICATION_RATIONALE": request.qualification_rationale,
                "GENERATED_INFERENCE": f"Generated via {self.model_name}",
                "sector": sector,
                "market": market,
                "language": language,
                "prompt_version": CLAUDE_PROMPT_VERSION,
            },
            evidence_references=[ev.source_url.strip() for ev in evidence_list if ev.source_url],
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
        # AI_MODEL defaults to the mock model's name; treat that as "not chosen".
        model_unset = settings.ai_model in ("", Settings.ai_model)
        anthropic_provider = AnthropicAIProvider(
            api_key=settings.ai_api_key,
            api_url=settings.ai_api_url,
            model_name=ANTHROPIC_DEFAULT_MODEL if model_unset else settings.ai_model,
            timeout=settings.ai_provider_timeout,
            max_output_tokens=settings.ai_max_output_tokens,
        )
        registry.register_ai_provider("anthropic", anthropic_provider)


def get_ai_outreach_provider(settings: Settings, repo: Any | None = None) -> AIProviderGateway:
    """Factory creating AI Outreach Provider Gateway with registry registration."""
    register_standard_ai_providers(settings)
    return AIProviderGateway(settings=settings, repo=repo)
