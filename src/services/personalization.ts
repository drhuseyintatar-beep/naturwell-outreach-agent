import type { Lead } from "../domain/models.js";

export interface PersonalizationContext {
  opening: string;
  reason: string;
  evidenceIds: string[];
}

/** Uses only lead fields and stored public evidence; it never infers commercial claims. */
export function createPersonalization(lead: Lead, language: string): PersonalizationContext {
  const evidence = lead.evidence.slice(0, 2);
  const contact = lead.contacts[0];
  const greetingName = contact?.fullName ? ` ${contact.fullName}` : "";
  const serviceText = lead.services.slice(0, 2).join(language === "de" ? " und " : " and ") || lead.sector;
  const opening = language === "de"
    ? `Guten Tag${greetingName},`
    : `Hello${greetingName},`;
  const reason = language === "de"
    ? `Auf Ihrer öffentlich zugänglichen Website ist Ihr Fokus auf ${serviceText} erkennbar. Deshalb möchten wir Ihnen Naturwell Healthcare kurz vorstellen.`
    : `Your public website highlights a focus on ${serviceText}. That is why we would like to briefly introduce Naturwell Healthcare.`;
  return { opening, reason, evidenceIds: evidence.map((item) => item.sourceUrl) };
}

