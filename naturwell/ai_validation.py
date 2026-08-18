from __future__ import annotations

import re
from typing import Any

from .models import Evidence, ValidationResult


# Common forbidden hallucination markers if not found in verified evidence
NUMERICAL_CLAIM_PATTERNS = [
    re.compile(r"\b\d+[\.,]?\d*\s*%", re.IGNORECASE),
    re.compile(r"\b\d+[\.,]?\d*\s*(?:prozent|percent)\b", re.IGNORECASE),
    re.compile(r"\b\d+[\.,]?\d*\s*(?:patienten|patients|behandlungen|treatments|eingriffe|surgeries)\b", re.IGNORECASE),
    re.compile(r"\b\d+[\.,]?\d*\s*(?:betten|beds|ärzte|doctors|mitarbeiter|employees)\b", re.IGNORECASE),
    re.compile(r"\b\d+[\.,]?\d*\s*(?:millionen|million|mrd|billion|mio|eur|euro|usd|\$)\b", re.IGNORECASE),
]

CREDENTIAL_PATTERNS = [
    re.compile(r"\b(?:iso\s*\d+|jci|tüv|tuev)\b", re.IGNORECASE),
    re.compile(r"\b(?:zertifiziert|certified|akkreditiert|accredited|zertifizierung|accreditation)\b", re.IGNORECASE),
    re.compile(r"\b(?:award-winning|preisträger|auszeichnung|gold\s*award|gold\s*standard)\b", re.IGNORECASE),
]

PARTNERSHIP_PATTERNS = [
    re.compile(r"\b(?:exklusiver\s+partner|exclusive\s+partner|exklusivpartner|partner\s+der\s+[A-ZÄÖÜ][a-zA-Zäöüß]+)\b", re.IGNORECASE),
    re.compile(r"\b(?:offizieller\s+partner|official\s+partner)\b", re.IGNORECASE),
    re.compile(r"\b(?:alleinvertretung|exclusive\s+contract|exklusivvertrag)\b", re.IGNORECASE),
]

UNSUPPORTED_NATURWELL_CLAIMS = [
    re.compile(r"\b(?:hospital networks|pediatric/family healthcare pathways|dedicated on-ground patient assistance|aftercare alignment)\b", re.IGNORECASE),
]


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


def validate_generated_draft(
    subject: str,
    body_text: str,
    verified_evidence: list[Evidence | dict[str, Any]],
    lead: Any,
    campaign: Any = None,
) -> ValidationResult:
    """
    Deterministic Hallucination Guard:
    Validates that draft copy does NOT contain unverified factual claims, unknown persons,
    unknown companies, unsupported statistics/metrics, fake credentials, or false partnerships.
    """
    issues: list[str] = []

    # 1. Content presence check
    if not subject or not subject.strip():
        issues.append("EMPTY_SUBJECT: Subject line is empty.")
    if not body_text or not body_text.strip():
        issues.append("EMPTY_BODY: Email body text is empty.")

    full_text = f"{subject}\n{body_text}".strip()

    # Extract all evidence excerpts into combined searchable text
    evidence_excerpts: list[str] = []
    for ev in verified_evidence:
        if isinstance(ev, dict):
            excerpt = ev.get("excerpt", "")
        else:
            excerpt = getattr(ev, "excerpt", "")
        if excerpt:
            evidence_excerpts.append(excerpt.strip())
    combined_evidence_text = " ".join(evidence_excerpts).lower()

    company_name = _get_field(lead, "company_name", "").strip()
    contact_name = _get_field(lead, "contact_name", "")
    contact_name = contact_name.strip() if contact_name else ""

    # 2. Unknown Person Check in Salutation
    salutation_match = re.search(
        r"(?:guten tag|sehr geehrte[rn]?|hallo|liebe[rn]?|hello|dear|merhaba|sayın)\s+([A-ZÄÖÜ][a-zA-Zäöüß\.\s\-]{2,50})(?:,|\n)",
        body_text,
        re.IGNORECASE,
    )
    if salutation_match:
        addressed_name = salutation_match.group(1).strip()
        # Clean honorifics and collective suffixes iteratively
        cleaned_addressed = re.sub(r"^(?:herr|frau|dr\.|prof\.|professor|mr\.|ms\.|mrs\.|team|kollegen|damen und herren|\s+)+", "", addressed_name, flags=re.IGNORECASE).strip()
        cleaned_addressed = re.sub(r"(?:\s+team|\s+kollegen|\s+healthcare\s+team|\s+partner)+$", "", cleaned_addressed, flags=re.IGNORECASE).strip()

        if cleaned_addressed and cleaned_addressed.lower() not in {"team", "partner", "kolleginnen", "kollegen", "damen und herren", "healthcare team"}:
            name_in_contact = contact_name and (cleaned_addressed.lower() in contact_name.lower() or contact_name.lower() in cleaned_addressed.lower())
            name_in_evidence = cleaned_addressed.lower() in combined_evidence_text
            name_in_company = company_name and (cleaned_addressed.lower() in company_name.lower() or company_name.lower() in cleaned_addressed.lower())

            if not (name_in_contact or name_in_evidence or name_in_company):
                issues.append(f"UNSUPPORTED_PERSON: Unsupported personal name '{addressed_name}' claimed without evidence.")

    # 3. Unsupported Numerical / Statistical Claims
    for pattern in NUMERICAL_CLAIM_PATTERNS:
        matches = pattern.findall(full_text)
        for match in matches:
            match_str = match.strip() if isinstance(match, str) else match[0].strip()
            # Allowed known standard phrases (e.g. 20-minute meeting)
            if re.search(r"20[\s\-]*(?:minuten|minütiges|minute|dakika)", match_str, re.IGNORECASE):
                continue
            if match_str.lower() not in combined_evidence_text:
                issues.append(f"UNSUPPORTED_METRIC: Unsupported numerical/statistical claim '{match_str}' not found in verified evidence.")

    # 4. Unsupported Credential / Certification / Award Claims
    for pattern in CREDENTIAL_PATTERNS:
        matches = pattern.findall(full_text)
        for match in matches:
            match_str = match.strip()
            if match_str.lower() not in combined_evidence_text:
                issues.append(f"UNSUPPORTED_CREDENTIAL: Unsupported credential/award claim '{match_str}' not found in verified evidence.")

    # 5. Unsupported Partnership / Exclusive Contract Claims
    for pattern in PARTNERSHIP_PATTERNS:
        matches = pattern.findall(full_text)
        for match in matches:
            match_str = match.strip()
            if match_str.lower() not in combined_evidence_text:
                issues.append(f"UNSUPPORTED_PARTNERSHIP: Unsupported partnership claim '{match_str}' not found in verified evidence.")

    # 6. Unsupported Naturwell Claims
    for pattern in UNSUPPORTED_NATURWELL_CLAIMS:
        matches = pattern.findall(full_text)
        for match in matches:
            match_str = match.strip()
            issues.append(f"UNSUPPORTED_NATURWELL_CLAIM: Unverified operational claim '{match_str}' found in draft.")

    # 7. Evaluation of result
    is_valid = len(issues) == 0
    validation_status = "passed" if is_valid else "failed"

    # Confidence score: base 1.0, minus 0.2 per issue, min 0.0
    confidence_score = max(0.0, round(1.0 - (len(issues) * 0.25), 2)) if not is_valid else 1.0

    return ValidationResult(
        is_valid=is_valid,
        validation_status=validation_status,
        issues=issues,
        confidence_score=confidence_score,
    )


class DeterministicHallucinationGuard:
    def validate(
        self,
        subject: str,
        body_text: str,
        verified_evidence: list[Evidence | dict[str, Any]],
        lead: Any,
        campaign: Any = None,
    ) -> ValidationResult:
        return validate_generated_draft(subject, body_text, verified_evidence, lead, campaign)
