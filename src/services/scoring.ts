import type { Lead, ScoreBreakdown } from "../domain/models.js";

const cap = (value: number) => Math.max(0, Math.min(25, value));

export function scoreLead(lead: Lead): ScoreBreakdown {
  const marketFit = lead.market === "DE" ? 25 : 10;
  const serviceFit = cap(lead.services.length * 6);
  const evidenceQuality = cap(lead.evidence.length * 5);
  const contactReadiness = cap(lead.contacts.filter((contact) => contact.email).length * 15);
  const total = marketFit + serviceFit + evidenceQuality + contactReadiness;
  const rationale = [
    `Market fit: ${lead.market === "DE" ? "Germany pilot market" : "outside initial pilot market"}.`,
    `${lead.services.length} publicly evidenced service descriptor(s).`,
    `${lead.evidence.length} public evidence item(s) recorded.`,
    `${lead.contacts.filter((contact) => contact.email).length} contact(s) with an email address.`
  ];
  return { marketFit, serviceFit, evidenceQuality, contactReadiness, total, rationale };
}

