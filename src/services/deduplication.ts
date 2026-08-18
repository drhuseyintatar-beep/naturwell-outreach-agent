import type { Lead } from "../domain/models.js";

const normalized = (value: string) => value.trim().toLowerCase().replace(/^https?:\/\/(www\.)?/, "").replace(/\/$/, "");

export function isDuplicateLead(candidate: Lead, existing: Lead[]): boolean {
  const website = normalized(candidate.websiteUrl);
  const emails = new Set(candidate.contacts.flatMap((contact) => contact.email ? [contact.email.toLowerCase()] : []));
  return existing.some((lead) => normalized(lead.websiteUrl) === website || lead.contacts.some((contact) => contact.email && emails.has(contact.email.toLowerCase())));
}

