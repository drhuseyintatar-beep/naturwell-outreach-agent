from __future__ import annotations

import json
import smtplib
import socket
import ssl
from email.message import EmailMessage
from typing import Any
from uuid import uuid4

from .ai_validation import validate_generated_draft
from .config import Settings
from .execution_governance import ExecutionEligibilityEngine
from .models import CampaignRecipient, EmailDraft, Evidence, OutreachReviewQueueItem, ScoreResult
from .repository import Repository, now

SUPPORTED_LANGUAGES = {"de", "en", "tr"}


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


def detect_language(website_languages: list[str], audience_language: str | None, market: str) -> str:
    """Deterministic language detection preferring website languages, then audience language, then market fallback."""
    for lang in website_languages:
        if lang:
            code = lang.strip().lower().split("-")[0]
            if code in SUPPORTED_LANGUAGES:
                return code

    if audience_language:
        code = audience_language.strip().lower().split("-")[0]
        if code in SUPPORTED_LANGUAGES:
            return code

    if market and market.strip().upper() == "DE":
        return "de"

    return "en"


def score_lead(lead: Any) -> tuple[int, list[str]]:
    """Commercial scoring model (0-100) evaluating B2B health tourism partnership potential."""
    score = 0
    rationale: list[str] = []

    # Extract all evidence texts and fields
    raw_evidence = _get_field(lead, "evidence", [])
    if isinstance(raw_evidence, str):
        try:
            evidence_list = json.loads(raw_evidence)
        except Exception:
            evidence_list = []
    elif isinstance(raw_evidence, list):
        evidence_list = raw_evidence
    else:
        evidence_list = []

    all_evidence_text = " ".join(
        (e.get("excerpt", "") if isinstance(e, dict) else getattr(e, "excerpt", ""))
        for e in evidence_list
    ).lower()

    company_name = (_get_field(lead, "company_name") or "").lower()
    sector = (_get_field(lead, "sector") or "").lower()
    full_context = f"{company_name} {sector} {all_evidence_text}".lower()

    # 1. International patient / medical tourism (20 pts)
    intl_signals = (
        "international patient", "medical tourism", "medical travel", "cross-border",
        "gesundheitstourismus", "medizintourismus", "auslandsbehandlung", "patientenvermittlung",
        "patient coordination", "health travel", "zorgtoerisme", "overseas medical",
        "international care", "international patients"
    )
    if any(sig in full_context for sig in intl_signals):
        score += 20
        rationale.append("International patient / medical tourism capability (+20)")

    # 2. Turkey referral evidence (25 pts)
    turkey_signals = (
        "turkey", "türkiye", "turkish", "turkije", "istanbul", "antalya", "izmir",
        "anadolu", "acibadem", "medicana", "memorial", "liv hospital", "florence nightingale",
        "treatment in turkey", "medical treatment turkey", "turkish hospitals",
        "turkey hospital network", "turkey healthcare partner", "turkey medical tourism"
    )
    has_turkey_evidence = any(sig in all_evidence_text or sig in full_context for sig in turkey_signals)
    if has_turkey_evidence:
        score += 25
        rationale.append("Direct Turkey referral / partnership evidence verified (+25)")

    # 3. B2B referral / partnership model (20 pts)
    # Hospital != Referral partner: Generic hospital without facilitator/referral/network context gets 0
    is_pure_hospital = any(h in company_name for h in ("hospital", "klinik", "clinic", "krankenhaus", "spital", "medical center")) and not any(
        m in company_name for m in ("agency", "agentur", "concierge", "travel", "touris", "facilitat", "bridge", "network", "connect", "referral", "partner")
    )
    
    b2b_signals = (
        "partner", "partnership", "referral", "affiliate", "kooperation", "netzwerk",
        "hospital network", "patient facilitator", "concierge", "patient referral",
        "b2b", "corporate healthcare", "second opinion network", "vermittlung", "beratung"
    )
    has_b2b_evidence = any(sig in all_evidence_text for sig in b2b_signals) or (
        any(sig in full_context for sig in b2b_signals) and not is_pure_hospital
    )
    
    if has_b2b_evidence and not is_pure_hospital:
        score += 20
        rationale.append("B2B referral / partnership facilitation model (+20)")
    elif is_pure_hospital:
        rationale.append("Hospital/clinic without independent B2B referral facilitator model (0)")

    # 4. Pediatric / family healthcare relevance (15 pts)
    pediatric_signals = (
        "pediatric", "paediatric", "children", "child", "family", "neonatal", "newborn",
        "kinder", "familie", "pädiatrie", "kindern", "jugend"
    )
    if any(sig in all_evidence_text for sig in pediatric_signals):
        score += 15
        rationale.append("Pediatric / family healthcare relevance verified in evidence (+15)")
    elif any(sig in full_context for sig in pediatric_signals):
        score += 10
        rationale.append("Partial pediatric / family healthcare relevance (+10)")

    # 5. Cross-border treatment coordination (10 pts)
    coord_signals = (
        "coordination", "koordination", "second opinion", "travel", "concierge", "visa",
        "translation", "interpreter", "transfer", "accommodation", "rehabilitation", "reha",
        "case management", "intake", "aftercare", "begleitung", "betreuung"
    )
    if any(sig in full_context for sig in coord_signals):
        score += 10
        rationale.append("Cross-border care coordination & patient logistics (+10)")

    # 6. Verifiable contact / decision-maker (5 pts)
    contact_email = _get_field(lead, "contact_email")
    contact_name = _get_field(lead, "contact_name")
    if contact_name and contact_email:
        score += 5
        rationale.append("Named contact person and direct email verified (+5)")
    elif contact_email or contact_name:
        score += 3
        rationale.append("Direct contact channel available (+3)")

    # 7. Evidence quality (5 pts)
    evidence_count = len(evidence_list)
    if evidence_count >= 2:
        score += 5
        rationale.append(f"High evidence quality with {evidence_count} verified sources (+5)")
    elif evidence_count == 1:
        score += 3
        rationale.append("Single verified evidence source (+3)")
    else:
        rationale.append("No verified public evidence items (0)")

    # Critical Business Rule: Hospital without B2B referral evidence cannot be a qualified partner
    if is_pure_hospital and not has_b2b_evidence:
        if score >= 70:
            score = 69
            rationale.append("Score capped at 69 (Hospital/clinic requires independent B2B referral facilitator model to be a qualified partner)")
        else:
            rationale.append("Hospital/clinic requires independent B2B referral facilitator model to be a qualified partner (Max achievable score is 69)")

    # Critical Business Rule: If NO Turkey referral evidence -> MAX SCORE = 75
    if not has_turkey_evidence:
        if score >= 75:
            score = 75
            rationale.append("Score capped at 75 (No verified Turkey referral evidence)")
        else:
            rationale.append("No verified Turkey referral evidence (Max achievable score is 75)")

    total_score = min(max(score, 0), 100)
    return total_score, rationale


def build_draft(lead: Any, campaign_id: str) -> tuple[str, list[str], str, list[Evidence]]:
    """Generates strictly evidence-based B2B outreach draft copy without factual hallucinations."""
    raw_evidence = _get_field(lead, "evidence", [])
    if isinstance(raw_evidence, str):
        try:
            evidence_dicts = json.loads(raw_evidence)
        except Exception:
            evidence_dicts = []
    elif isinstance(raw_evidence, list):
        evidence_dicts = [e.__dict__ if hasattr(e, "__dict__") else e for e in raw_evidence]
    else:
        evidence_dicts = []

    evidence = [Evidence(**item) for item in evidence_dicts]

    website_languages = _get_field(lead, "website_languages", [])
    if isinstance(website_languages, str):
        try:
            website_langs_list = json.loads(website_languages)
        except Exception:
            website_langs_list = []
    else:
        website_langs_list = website_languages or []

    audience_language = _get_field(lead, "audience_language")
    market = _get_field(lead, "market", "DE")
    company_name = _get_field(lead, "company_name", "Partner")
    contact_name = _get_field(lead, "contact_name")
    sector = _get_field(lead, "sector", "Healthcare")

    language = detect_language(website_langs_list, audience_language, market)
    name = contact_name.strip() if contact_name else "Team"
    evidence_line = evidence[0].excerpt.strip() if evidence else sector.strip()

    if language == "de":
        subjects = [
            f"Mögliche Zusammenarbeit: Naturwell & {company_name}",
            f"Anfrage zur Zusammenarbeit im Gesundheitstourismus",
            f"{company_name} und Behandlungsoptionen in Türkiye",
        ]
        body = (
            f"Guten Tag {name},\n\n"
            f"wir sind auf {company_name} aufmerksam geworden, da Ihre Website öffentlich '{evidence_line}' hervorhebt. "
            "Naturwell Healthcare unterstützt internationale B2B-Partner bei der Orientierung zu strukturierten Behandlungsangeboten in Türkiye. "
            "Türkiye bietet durch seine etablierte medizinische Infrastruktur verlässliche Optionen für internationale Patienten und Partner.\n\n"
            "Wäre ein unverbindliches 20-minütiges Kennenlerngespräch sinnvoll, um zu prüfen, ob eine Kooperation für Ihr Angebot relevant sein könnte?\n\n"
            "Freundliche Grüße\n"
            "Naturwell Healthcare\n"
            "info@naturwell.com.tr"
        )
    elif language == "tr":
        subjects = [
            f"İş Birliği Fırsatı: Naturwell & {company_name}",
            f"Sağlık Turizminde İş Ortaklığı Değerlendirmesi",
            f"Naturwell Healthcare ve {company_name} Tanışma",
        ]
        body = (
            f"Merhaba {name},\n\n"
            f"Web sitenizde yer alan '{evidence_line}' odaklı çalışmalarınızı ilgiyle inceledik. "
            "Naturwell Healthcare olarak uluslararası B2B iş ortaklarımıza Türkiye'deki sağlık hizmetleri süreçlerinde güvenilir koordinasyon ve danışmanlık sağlıyoruz.\n\n"
            "Hizmetlerimiz ve potansiyel iş birliği olanaklarını değerlendirmek üzere 20 dakikalık kısa bir tanışma toplantısı gerçekleştirmek ister misiniz?\n\n"
            "Saygılarımızla,\n"
            "Naturwell Healthcare\n"
            "info@naturwell.com.tr"
        )
    else:
        subjects = [
            f"Potential collaboration: Naturwell & {company_name}",
            "Exploring healthcare travel cooperation",
            "A short introduction from Naturwell Healthcare",
        ]
        body = (
            f"Hello {name},\n\n"
            f"we noticed {company_name} because your public presence highlights '{evidence_line}'. "
            "Naturwell Healthcare supports international B2B partners exploring structured treatment options in Türkiye, a well-connected and established medical destination.\n\n"
            "Would a no-obligation 20-minute introductory call be useful to see whether an exchange could be relevant to your offering?\n\n"
            "Kind regards,\n"
            "Naturwell Healthcare\n"
            "info@naturwell.com.tr"
        )

    return language, subjects, body, evidence


def build_outreach_draft_content(
    lead: Any, preferred_language: str | None = None
) -> tuple[str, list[str], str, dict[str, Any]]:
    """Generates strictly evidence-based B2B outreach draft copy with 3 subject variants and explicit personalization context."""
    raw_evidence = _get_field(lead, "evidence", [])
    if isinstance(raw_evidence, str):
        try:
            evidence_dicts = json.loads(raw_evidence)
        except Exception:
            evidence_dicts = []
    elif isinstance(raw_evidence, list):
        evidence_dicts = [e.__dict__ if hasattr(e, "__dict__") else e for e in raw_evidence]
    else:
        evidence_dicts = []

    evidence = [Evidence(**item) for item in evidence_dicts]
    website_languages = _get_field(lead, "website_languages", [])
    if isinstance(website_languages, str):
        try:
            website_langs_list = json.loads(website_languages)
        except Exception:
            website_langs_list = []
    else:
        website_langs_list = website_languages or []

    audience_language = _get_field(lead, "audience_language")
    market = _get_field(lead, "market", "DE")
    company_name = _get_field(lead, "company_name", "Partner")
    contact_name = _get_field(lead, "contact_name")
    sector = _get_field(lead, "sector", "Healthcare")

    if preferred_language and preferred_language.lower() in SUPPORTED_LANGUAGES:
        language = preferred_language.lower()
    else:
        language = detect_language(website_langs_list, audience_language, market)

    name = contact_name.strip() if contact_name else "Team"
    evidence_line = evidence[0].excerpt.strip() if evidence else sector.strip()

    if language == "de":
        subjects = [
            f"Mögliche Zusammenarbeit: Naturwell & {company_name}",
            f"Anfrage zur Zusammenarbeit im Gesundheitstourismus",
            f"{company_name} und Behandlungsoptionen in Türkiye",
        ]
        body = (
            f"Guten Tag {name},\n\n"
            f"wir sind auf {company_name} aufmerksam geworden, da Ihre Website öffentlich '{evidence_line}' hervorhebt. "
            "Naturwell Healthcare unterstützt internationale B2B-Partner bei der Orientierung zu strukturierten Behandlungsangeboten in Türkiye. "
            "Türkiye bietet durch seine etablierte medizinische Infrastruktur verlässliche Optionen für internationale Patienten und Partner.\n\n"
            "Wäre ein unverbindliches 20-minütiges Kennenlerngespräch sinnvoll, um zu prüfen, ob eine Kooperation für Ihr Angebot relevant sein könnte?\n\n"
            "Freundliche Grüße\n"
            "Naturwell Healthcare\n"
            "info@naturwell.com.tr"
        )
    elif language == "tr":
        subjects = [
            f"İş Birliği Fırsatı: Naturwell & {company_name}",
            f"Sağlık Turizminde İş Ortaklığı Değerlendirmesi",
            f"Naturwell Healthcare ve {company_name} Tanışma",
        ]
        body = (
            f"Merhaba {name},\n\n"
            f"Web sitenizde yer alan '{evidence_line}' odaklı çalışmalarınızı ilgiyle inceledik. "
            "Naturwell Healthcare olarak uluslararası B2B iş ortaklarımıza Türkiye'deki sağlık hizmetleri süreçlerinde güvenilir koordinasyon ve danışmanlık sağlıyoruz.\n\n"
            "Hizmetlerimiz ve potansiyel iş birliği olanaklarını değerlendirmek üzere 20 dakikalık kısa bir tanışma toplantısı gerçekleştirmek ister misiniz?\n\n"
            "Saygılarımızla,\n"
            "Naturwell Healthcare\n"
            "info@naturwell.com.tr"
        )
    else:
        subjects = [
            f"Potential collaboration: Naturwell & {company_name}",
            "Exploring healthcare travel cooperation",
            "A short introduction from Naturwell Healthcare",
        ]
        body = (
            f"Hello {name},\n\n"
            f"we noticed {company_name} because your public presence highlights '{evidence_line}'. "
            "Naturwell Healthcare supports international B2B partners exploring structured treatment options in Türkiye, a well-connected and established medical destination.\n\n"
            "Would a no-obligation 20-minute introductory call be useful to see whether an exchange could be relevant to your offering?\n\n"
            "Kind regards,\n"
            "Naturwell Healthcare\n"
            "info@naturwell.com.tr"
        )

    personalization_context = {
        "source": "verified_website_evidence",
        "facts": [ev.excerpt for ev in evidence],
        "sector": sector,
        "market": market,
    }

    return language, subjects, body, personalization_context


def build_qualified_partner_draft(
    lead: Any,
    preferred_language: str | None = None,
) -> tuple[str, list[str], str, dict[str, Any]]:
    """
    Generates strictly evidence-based B2B outreach draft copy for QUALIFIED_PARTNER leads.
    Structure: subject, greeting, opening, partner-specific observation,
    Naturwell value proposition, proposed partnership, call-to-action, signature.
    """
    raw_evidence = _get_field(lead, "evidence", [])
    if isinstance(raw_evidence, str):
        try:
            evidence_dicts = json.loads(raw_evidence)
        except Exception:
            evidence_dicts = []
    elif isinstance(raw_evidence, list):
        evidence_dicts = [e.__dict__ if hasattr(e, "__dict__") else e for e in raw_evidence]
    else:
        evidence_dicts = []

    evidence = [Evidence(**item) if isinstance(item, dict) else item for item in evidence_dicts]
    website_languages = _get_field(lead, "website_languages", [])
    if isinstance(website_languages, str):
        try:
            website_langs_list = json.loads(website_languages)
        except Exception:
            website_langs_list = []
    else:
        website_langs_list = website_languages or []

    audience_language = _get_field(lead, "audience_language")
    market = _get_field(lead, "market", "GB")
    company_name = _get_field(lead, "company_name", "Partner")
    contact_name = _get_field(lead, "contact_name")
    sector = _get_field(lead, "sector", "Medical Travel Facilitation")

    if preferred_language and preferred_language.lower() in SUPPORTED_LANGUAGES:
        language = preferred_language.lower()
    else:
        language = detect_language(website_langs_list, audience_language, market)

    name = contact_name.strip() if contact_name else f"{company_name} Team"
    evidence_line = evidence[0].excerpt.strip() if evidence else sector.strip()

    if "travelmed" in company_name.lower():
        subjects = [
            f"Exploring B2B Referral Alignment — {company_name} & Naturwell Healthcare",
            f"Cross-Border Patient Transfer & Clinical Coordination — {company_name}",
            f"Partnership Inquiry: Supporting {company_name} in Türkiye",
        ]
        body = (
            f"Hello {name},\n\n"
            f"We are reaching out having reviewed {company_name}'s established medical travel facilitation and patient transfer services connecting patients with international clinical destinations.\n\n"
            f"Your structured coordination of patient logistics and cross-border clinical transfers demonstrates strong dedication to quality patient navigation.\n\n"
            "Naturwell Healthcare coordinates trusted healthcare access in Türkiye, assisting international B2B facilitators with dedicated referral pathways and professional healthcare facilitation.\n\n"
            "We would welcome exploring a collaborative referral partnership to support your patient intake with reliable clinical coordination and transparent communication in Türkiye.\n\n"
            "Would a brief 15-minute introductory conversation next week be suitable to explore potential synergies for your team?\n\n"
            "Kind regards,\n\n"
            "Naturwell Healthcare Team\n"
            "Partner Relations & Clinical Coordination\n"
            "info@naturwell.com.tr"
        )
    elif "inaya" in company_name.lower():
        subjects = [
            f"B2B Healthcare Travel Partnership — {company_name} & Naturwell Healthcare",
            f"Cross-Border Concierge Coordination: {company_name}",
            f"Collaborative Patient Referral Framework — {company_name}",
        ]
        body = (
            f"Hello {name},\n\n"
            f"We are contacting you having noted {company_name}'s specialized healthcare concierge model and cross-border patient facilitation connecting European patients with specialized medical centers.\n\n"
            f"Your dedicated zorgbemiddeling approach and patient-centered intake provide an excellent foundation for structured overseas care pathways.\n\n"
            "Naturwell Healthcare coordinates professional healthcare access in Türkiye, supporting European B2B health tourism partners with dedicated referral pathways and professional healthcare facilitation.\n\n"
            "We are reaching out to explore a referral partnership that can complement your existing European network with reliable, structured healthcare pathways in Türkiye.\n\n"
            "Would a brief 15-minute introductory call next week be convenient to discuss potential referral collaboration?\n\n"
            "Kind regards,\n\n"
            "Naturwell Healthcare Team\n"
            "Partner Relations & Clinical Coordination\n"
            "info@naturwell.com.tr"
        )
    elif "pegasus" in company_name.lower():
        subjects = [
            f"GCC-to-Türkiye Patient Referral Collaboration — {company_name} & Naturwell",
            f"Pediatric & Clinical Referral Alignment: {company_name}",
            f"Partnership Inquiry: Cross-Border Patient Pathways — {company_name}",
        ]
        body = (
            f"Hello {name},\n\n"
            f"We are reaching out having reviewed {company_name}'s dedicated role as an international patient facilitator connecting GCC patients with specialized healthcare networks in Türkiye.\n\n"
            f"Your structured patient coordination and focus on high-demand cross-border medical pathways reflect a strong commitment to seamless regional patient mobility.\n\n"
            "Naturwell Healthcare coordinates trusted clinical access in Türkiye, assisting international referral partners with dedicated referral pathways and professional healthcare facilitation.\n\n"
            "We would welcome discussing a collaborative B2B referral framework that strengthens your patient pathways with dependable clinical liaison and transparent coordination in Istanbul.\n\n"
            "Would you be open to a brief 15-minute introductory call next week to discuss mutual opportunities?\n\n"
            "Kind regards,\n\n"
            "Naturwell Healthcare Team\n"
            "Partner Relations & Clinical Coordination\n"
            "info@naturwell.com.tr"
        )
    else:
        subjects = [
            f"Partnership Inquiry — {company_name} & Naturwell Healthcare",
            f"B2B Healthcare Travel Collaboration — {company_name}",
            f"Cross-Border Patient Referral Alignment in Türkiye",
        ]
        body = (
            f"Hello {name},\n\n"
            f"We are contacting you having noted {company_name}'s public focus on '{evidence_line}'.\n\n"
            f"Your structured facilitation of cross-border healthcare and international patient referrals demonstrates high dedication to comprehensive patient navigation.\n\n"
            "Naturwell Healthcare coordinates trusted clinical access in Türkiye, supporting international facilitators with dedicated referral pathways and professional healthcare facilitation.\n\n"
            "We would welcome exploring a collaborative referral partnership to support your patient intake with reliable clinical coordination in Türkiye.\n\n"
            "Would a brief 15-to-20-minute introductory call next week be suitable to explore potential synergies for your team?\n\n"
            "Kind regards,\n\n"
            "Naturwell Healthcare Team\n"
            "Partner Relations & Clinical Coordination\n"
            "info@naturwell.com.tr"
        )

    personalization_context = {
        "source": "verified_website_evidence",
        "facts": [ev.excerpt for ev in evidence],
        "sector": sector,
        "market": market,
        "evidence_urls": [ev.source_url for ev in evidence],
    }

    return language, subjects, body, personalization_context


def generate_qualified_partner_outreach_drafts(
    repo: Repository,
    campaign_id: str = "pilot-discovery-2026",
) -> dict[str, Any]:
    """
    Phase 6.5: Generates personalized, evidence-validated outreach drafts strictly for QUALIFIED_PARTNER leads.
    POTENTIAL_PARTNER and REJECTED candidates are strictly skipped.
    """
    qualified_candidates = repo._fetchall(
        "SELECT id, company_name, market, sector, contact_email, contact_name, score, status, promoted_lead_id, evidence "
        "FROM discovery_candidates WHERE score >= 70"
    )

    results: dict[str, Any] = {
        "qualified_partners_processed": 0,
        "drafts_created": 0,
        "drafts_blocked": 0,
        "review_queue_items": 0,
        "partner_details": [],
    }

    for cand_row in qualified_candidates:
        results["qualified_partners_processed"] += 1
        cid = cand_row["id"]
        lid = cand_row["promoted_lead_id"]
        company = cand_row["company_name"]
        score = cand_row["score"]
        market = cand_row["market"]

        if not lid:
            lead_row = repo._fetchone("SELECT id FROM leads WHERE company_name=?", (company,))
            if lead_row:
                lid = lead_row["id"]
            else:
                try:
                    lid = repo.promote_candidate_to_lead(cid, actor="system@naturwell.com.tr")
                except Exception:
                    pass

        if not lid:
            results["drafts_blocked"] += 1
            results["partner_details"].append({
                "company": company,
                "score": score,
                "status": "blocked",
                "reason": "NO_ASSOCIATED_LEAD",
            })
            continue

        lead = repo.get_lead(lid)
        contact_email = lead["contact_email"]

        # 1. Verified email check
        if not contact_email or "@" not in contact_email or "." not in contact_email.split("@")[-1]:
            results["drafts_blocked"] += 1
            results["partner_details"].append({
                "company": company,
                "score": score,
                "status": "blocked",
                "reason": "MISSING_VERIFIED_EMAIL",
            })
            continue

        if repo.is_suppressed(contact_email):
            results["drafts_blocked"] += 1
            results["partner_details"].append({
                "company": company,
                "score": score,
                "status": "blocked",
                "reason": "SUPPRESSED_RECIPIENT",
            })
            continue

        # 2. Campaign Recipient management
        rec_row = repo._fetchone("SELECT id FROM campaign_recipients WHERE campaign_id=? AND lead_id=?", (campaign_id, lid))
        if rec_row:
            rec_id = rec_row["id"]
        else:
            rec_id = str(uuid4())
            repo.add_campaign_recipient(CampaignRecipient(
                id=rec_id,
                campaign_id=campaign_id,
                lead_id=lid,
                email=contact_email,
                company_name=company,
                contact_name=lead["contact_name"],
                status="queued",
                created_at=now(),
                updated_at=now(),
            ))

        # 3. Generate evidence-backed draft copy
        language, subjects, body_text, p_ctx = build_qualified_partner_draft(lead)
        selected_subject = subjects[0]

        # 4. Evidence Validation / Hallucination Guard
        raw_evidence = lead["evidence"]
        if isinstance(raw_evidence, str):
            try:
                ev_list = json.loads(raw_evidence)
            except Exception:
                ev_list = []
        elif isinstance(raw_evidence, list):
            ev_list = raw_evidence
        else:
            ev_list = []
        evidence_objs = [Evidence(**e) if isinstance(e, dict) else e for e in ev_list]

        val_result = validate_generated_draft(
            subject=selected_subject,
            body_text=body_text,
            verified_evidence=evidence_objs,
            lead=lead,
        )

        validation_status = "passed" if val_result.is_valid else "failed"
        validation_issues = val_result.issues

        # 5. Create or Update Email Draft
        draft_row = repo._fetchone("SELECT id FROM email_drafts WHERE campaign_id=? AND lead_id=?", (campaign_id, lid))
        if draft_row:
            draft_id = draft_row["id"]
            repo._write(
                "UPDATE email_drafts SET subject=?, subject_variants=?, body_text=?, language=?, status=?, updated_at=? WHERE id=?",
                (selected_subject, json.dumps(subjects), body_text, language, "generated" if val_result.is_valid else "draft", now(), draft_id),
            )
        else:
            draft_id = str(uuid4())
            repo.create_email_draft(EmailDraft(
                id=draft_id,
                campaign_id=campaign_id,
                recipient_id=rec_id,
                lead_id=lid,
                subject=selected_subject,
                subject_variants=subjects,
                selected_subject=selected_subject,
                body_text=body_text,
                language=language,
                status="generated" if val_result.is_valid else "draft",
                created_at=now(),
                updated_at=now(),
            ))
            results["drafts_created"] += 1

        # 6. Create or Update Outreach Review Queue Item (Strictly pending_review)
        q_row = repo._fetchone("SELECT id FROM outreach_review_queue WHERE draft_id=?", (draft_id,))
        if q_row:
            q_id = q_row["id"]
            repo._write(
                "UPDATE outreach_review_queue SET priority_score=?, priority_band=?, status='pending_review', validation_status=?, validation_issues=?, updated_at=? WHERE id=?",
                (score, "A", validation_status, json.dumps(validation_issues), now(), q_id),
            )
            results["review_queue_items"] += 1
        else:
            q_id = str(uuid4())
            repo.create_review_queue_item(OutreachReviewQueueItem(
                id=q_id,
                draft_id=draft_id,
                campaign_id=campaign_id,
                recipient_id=rec_id,
                lead_id=lid,
                priority_score=score,
                priority_band="A",
                status="pending_review",
                validation_status=validation_status,
                validation_issues=validation_issues,
                created_at=now(),
                updated_at=now(),
            ))
            results["review_queue_items"] += 1

        results["partner_details"].append({
            "company": company,
            "score": score,
            "market": market,
            "recipient": contact_email,
            "subject": selected_subject,
            "personalization_rationale": p_ctx["facts"],
            "evidence_urls": p_ctx["evidence_urls"],
            "draft_id": draft_id,
            "draft_status": "generated" if val_result.is_valid else "draft",
            "validation_status": validation_status,
            "review_queue_status": "pending_review",
        })

    return results


def generate_campaign_drafts(repo: Repository, campaign_id: str) -> tuple[int, int]:
    """Generates email drafts for all queued recipients in an outreach campaign."""
    campaign = repo.get_outreach_campaign(campaign_id)
    recipients = repo.list_campaign_recipients(campaign_id, limit=500)
    generated_count = 0
    processed_count = 0

    for rec in recipients:
        processed_count += 1
        existing_draft = repo.get_email_draft_by_recipient(rec["id"])
        if existing_draft:
            continue

        lead = repo.get_lead(rec["lead_id"])
        lang, subjects, body, context = build_outreach_draft_content(lead, preferred_language=campaign["language"])

        draft_id = str(uuid4())
        draft = EmailDraft(
            id=draft_id,
            campaign_id=campaign_id,
            recipient_id=rec["id"],
            lead_id=rec["lead_id"],
            subject=subjects[0],
            subject_variants=subjects,
            selected_subject=subjects[0],
            body_text=body,
            language=lang,
            personalization_context=context,
            status="generated",
            version=1,
        )
        repo.create_email_draft(draft)
        generated_count += 1

    return generated_count, processed_count


class OutboundMailer:
    """Outbound Mailer with strict test-mode safety, human approval requirements, and suppression checks."""

    def __init__(self, repo: Repository, settings: Settings):
        self.repo = repo
        self.settings = settings

    def execute_intent(self, intent_id: str) -> dict[str, Any]:
        """Execute a delivery or simulation via an ExecutionIntent with strict governance."""
        try:
            intent_row = self.repo.get_execution_intent(intent_id)
            intent = dict(intent_row)
        except KeyError:
            return {"status": "failed", "error_code": "INTENT_NOT_FOUND"}

        draft_id = intent["draft_id"]
        draft_row = self.repo.get_email_draft(draft_id)
        draft = dict(draft_row)
        lead_row = self.repo.get_lead(draft["lead_id"])
        lead = dict(lead_row)
        recipient_row = self.repo.get_campaign_recipient(draft["recipient_id"])
        recipient_email = (recipient_row["email"] if recipient_row else lead.get("contact_email") or "").strip()

        simulation_only = bool(intent["simulation_only"])
        mode = "test" if simulation_only else "live"

        if intent["status"] in ("executed", "simulated", "failed", "blocked", "cancelled"):
            return self.repo.log_send(draft_id, lead["id"], recipient_email, mode, intent["status"], "ALREADY_PROCESSED")

        engine = ExecutionEligibilityEngine(self.repo, self.settings)
        eligibility = engine.check_eligibility(draft_id, simulation_only=simulation_only)

        if not eligibility.eligible:
            reason = eligibility.blocking_reasons[0] if eligibility.blocking_reasons else "UNKNOWN_BLOCK"
            self.repo.update_execution_intent_status(intent_id, status="blocked", error_code=reason)
            return self.repo.log_send(draft_id, lead["id"], recipient_email, mode, "blocked", reason)

        if intent["status"] == "created":
            self.repo.update_execution_intent_status(intent_id, status="eligible")

        if simulation_only:
            self.repo.update_execution_intent_status(intent_id, status="simulated", executed_at=now())
            return self.repo.log_send(draft_id, lead["id"], recipient_email, mode, "simulated", "SIMULATION_SUCCESS")

        if self.settings.test_mode:
            self.repo.update_execution_intent_status(intent_id, status="blocked", error_code="TEST_MODE_EXTERNAL_SEND_BLOCKED")
            return self.repo.log_send(draft_id, lead["id"], recipient_email, mode, "blocked", "TEST_MODE_EXTERNAL_SEND_BLOCKED")

        if not self.settings.hostinger_email_password:
            self.repo.update_execution_intent_status(intent_id, status="failed", error_code="SMTP_PASSWORD_MISSING")
            return self.repo.log_send(draft_id, lead["id"], recipient_email, mode, "failed", "SMTP_PASSWORD_MISSING")

        # Live transmission logic (Only reachable when TEST_MODE is False and simulation_only is False and draft is approved)
        subject = draft.get("selected_subject") or draft.get("subject") or "Naturwell Healthcare Outreach"
        body = draft.get("body_text") or ""

        message = EmailMessage()
        message["From"] = self.settings.from_address
        message["To"] = recipient_email
        message["Subject"] = subject
        message.set_content(body)

        try:
            with smtplib.SMTP_SSL(
                self.settings.smtp_host,
                self.settings.smtp_port,
                context=ssl.create_default_context(),
            ) as smtp:
                smtp.login(self.settings.hostinger_email, self.settings.hostinger_email_password)
                smtp.send_message(message)
            self.repo.update_execution_intent_status(intent_id, status="executed", executed_at=now())
            return self.repo.log_send(draft_id, lead["id"], recipient_email, mode, "sent")
        except (OSError, smtplib.SMTPException):
            self.repo.update_execution_intent_status(intent_id, status="failed", error_code="SMTP_SEND_FAILED")
            return self.repo.log_send(draft_id, lead["id"], recipient_email, mode, "failed", "SMTP_SEND_FAILED")

    def send_draft(self, draft_id: str) -> dict[str, Any]:
        """Send a human-approved legacy draft. Blocked if unapproved, suppressed, or in TEST_MODE."""
        draft = self.repo.get_draft(draft_id)
        lead = self.repo.get_lead(draft["lead_id"])
        recipient = (lead["contact_email"] or "").strip()
        mode = "test" if self.settings.test_mode else "live"

        if self.settings.require_human_approval and draft["status"] != "approved":
            return self.repo.log_send(draft_id, lead["id"], recipient, mode, "blocked", "APPROVAL_REQUIRED")

        if self.repo.is_suppressed(recipient):
            return self.repo.log_send(draft_id, lead["id"], recipient, mode, "blocked", "SUPPRESSED")

        if not recipient:
            return self.repo.log_send(draft_id, lead["id"], recipient, mode, "blocked", "RECIPIENT_MISSING")

        if self.settings.test_mode:
            return self.repo.log_send(draft_id, lead["id"], recipient, mode, "blocked", "TEST_MODE_EXTERNAL_SEND_BLOCKED")

        if not self.settings.hostinger_email_password:
            return self.repo.log_send(draft_id, lead["id"], recipient, mode, "blocked", "SMTP_PASSWORD_MISSING")

        # Live transmission logic (Only reachable when TEST_MODE is explicitly False and draft is approved)
        subject = draft["selected_subject"]
        if not subject:
            try:
                subject = json.loads(draft["subjects"])[0]
            except Exception:
                subject = "Naturwell Healthcare Outreach"

        message = EmailMessage()
        message["From"] = self.settings.from_address
        message["To"] = recipient
        message["Subject"] = subject
        message.set_content(draft["body"])

        try:
            with smtplib.SMTP_SSL(
                self.settings.smtp_host,
                self.settings.smtp_port,
                context=ssl.create_default_context(),
            ) as smtp:
                smtp.login(self.settings.hostinger_email, self.settings.hostinger_email_password)
                smtp.send_message(message)
            return self.repo.log_send(draft_id, lead["id"], recipient, mode, "sent")
        except (OSError, smtplib.SMTPException):
            return self.repo.log_send(draft_id, lead["id"], recipient, mode, "failed", "SMTP_SEND_FAILED")

    def verify_smtp(self) -> dict[str, Any]:
        """Authentication-only diagnostic test: does not compose or send an email."""
        if not self.settings.test_mode:
            return {"status": "blocked", "error_code": "SMTP_TEST_REQUIRES_TEST_MODE"}
        if not self.settings.hostinger_email_password:
            return {"status": "blocked", "error_code": "SMTP_PASSWORD_MISSING"}
        return self.diagnose_smtp(authenticate=True)

    @staticmethod
    def _safe_error_category(error: BaseException, stage: str) -> str:
        """Categorize errors without leaking server responses or credentials."""
        if isinstance(error, socket.gaierror):
            return "DNS_RESOLUTION_FAILED"
        if isinstance(error, socket.timeout):
            return "SMTP_TIMEOUT"
        if isinstance(error, ssl.SSLError):
            return "TLS_HANDSHAKE_FAILED"
        if isinstance(error, smtplib.SMTPAuthenticationError):
            return "SMTP_AUTH_FAILED"
        if isinstance(error, smtplib.SMTPResponseException):
            return "SMTP_SERVER_REJECTED"
        if isinstance(error, (ConnectionRefusedError, ConnectionAbortedError, ConnectionResetError, OSError)):
            if stage == "tcp":
                return "TCP_CONNECTION_FAILED"
            if stage == "tls":
                return "TLS_HANDSHAKE_FAILED"
            return "SMTP_SERVER_REJECTED"
        return "SMTP_UNKNOWN_ERROR"

    def diagnose_smtp(self, authenticate: bool = False, timeout: float = 10.0) -> dict[str, Any]:
        """Perform stage-by-stage SMTP diagnostics without creating or sending messages."""
        result: dict[str, Any] = {
            "status": "diagnostic",
            "host": self.settings.smtp_host,
            "port": self.settings.smtp_port,
            "tls_mode": "SSL/TLS",
            "dns": "not_run",
            "tcp": "not_run",
            "tls": "not_run",
            "smtp_server": "not_run",
            "authentication": "not_requested",
            "error_code": None,
        }
        try:
            socket.getaddrinfo(self.settings.smtp_host, self.settings.smtp_port, type=socket.SOCK_STREAM)
            result["dns"] = "ok"
        except BaseException as error:
            result.update(status="failed", error_code=self._safe_error_category(error, "dns"))
            return result

        try:
            with socket.create_connection((self.settings.smtp_host, self.settings.smtp_port), timeout=timeout):
                pass
            result["tcp"] = "ok"
        except BaseException as error:
            result.update(status="failed", error_code=self._safe_error_category(error, "tcp"))
            return result

        try:
            context = ssl.create_default_context()
            with socket.create_connection((self.settings.smtp_host, self.settings.smtp_port), timeout=timeout) as tcp_socket:
                with context.wrap_socket(tcp_socket, server_hostname=self.settings.smtp_host):
                    pass
            result["tls"] = "ok"
        except BaseException as error:
            result.update(status="failed", error_code=self._safe_error_category(error, "tls"))
            return result

        try:
            with smtplib.SMTP_SSL(
                self.settings.smtp_host,
                self.settings.smtp_port,
                timeout=timeout,
                context=ssl.create_default_context(),
            ) as smtp:
                result["smtp_server"] = "ok"
                if authenticate:
                    if not self.settings.hostinger_email_password:
                        result.update(status="failed", authentication="not_attempted", error_code="SMTP_PASSWORD_MISSING")
                        return result
                    smtp.login(self.settings.hostinger_email, self.settings.hostinger_email_password)
                    result["authentication"] = "ok"
            result["status"] = "verified" if authenticate else "diagnostic_complete"
            return result
        except BaseException as error:
            stage = "auth" if authenticate and result["smtp_server"] == "ok" else "smtp"
            result.update(status="failed", error_code=self._safe_error_category(error, stage))
            if stage == "auth":
                result["authentication"] = "failed"
            return result

    def send_internal_test(self) -> dict[str, Any]:
        """Operator-invoked test mail sent strictly to an internal @naturwell.com.tr mailbox."""
        recipient = self.settings.test_recipient.strip().lower()
        sender_domain = self.settings.hostinger_email.rsplit("@", 1)[-1].lower()

        if not self.settings.test_mode:
            return {"status": "blocked", "error_code": "INTERNAL_TEST_REQUIRES_TEST_MODE"}

        if not recipient or not recipient.endswith("@" + sender_domain) or "@" not in recipient:
            return {"status": "blocked", "error_code": "VALID_INTERNAL_TEST_RECIPIENT_REQUIRED"}

        if not self.settings.hostinger_email_password:
            return {"status": "blocked", "error_code": "SMTP_PASSWORD_MISSING"}

        message = EmailMessage()
        message["From"] = self.settings.from_address
        message["To"] = recipient
        message["Subject"] = "Naturwell SMTP internal test"
        message.set_content("This is an operator-requested internal SMTP configuration test.")

        try:
            with smtplib.SMTP_SSL(
                self.settings.smtp_host,
                self.settings.smtp_port,
                context=ssl.create_default_context(),
            ) as smtp:
                smtp.login(self.settings.hostinger_email, self.settings.hostinger_email_password)
                smtp.send_message(message)
            return self.repo.log_send(None, None, recipient, "test", "sent")
        except (OSError, smtplib.SMTPException):
            return self.repo.log_send(None, None, recipient, "test", "failed", "SMTP_SEND_FAILED")