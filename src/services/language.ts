import type { LanguageCode, Lead } from "../domain/models.js";

/** Website language takes precedence over declared audience language, then market fallback. */
export function determineLanguage(lead: Lead): LanguageCode {
  if (lead.websiteLanguages.length > 0) return lead.websiteLanguages[0];
  if (lead.communicationLanguage) return lead.communicationLanguage;
  return lead.market === "DE" ? "de" : "en";
}

