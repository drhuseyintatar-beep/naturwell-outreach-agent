import { randomUUID } from "node:crypto";
import type { Campaign, EmailDraft, Lead } from "../domain/models.js";
import { createPersonalization } from "./personalization.js";

export function createEmailDraft(lead: Lead, campaign: Campaign, language: string): EmailDraft {
  const personalized = createPersonalization(lead, language);
  const de = language === "de";
  const subjects = de
    ? [`Mögliche Zusammenarbeit im Gesundheitstourismus`, `Naturwell Healthcare × ${lead.companyName}`, `Austausch zu Behandlungsoptionen in der Türkei`]
    : [`Potential healthcare tourism collaboration`, `Naturwell Healthcare × ${lead.companyName}`, `A conversation about treatment options in Türkiye`];
  const body = de
    ? `${personalized.opening}\n\n${personalized.reason}\n\nNaturwell Healthcare unterstützt internationale Interessenten dabei, Informationen zu Gesundheitsleistungen in der Türkei strukturiert einzuordnen. Wir möchten lediglich prüfen, ob ein unverbindlicher fachlicher Austausch für ${lead.companyName} grundsätzlich relevant sein könnte.\n\nHätten Sie in den nächsten zwei Wochen 20 Minuten für ein kurzes Kennenlerngespräch?\n\nFreundliche Grüße\nNaturwell Healthcare\ninfo@naturwell.com.tr`
    : `${personalized.opening}\n\n${personalized.reason}\n\nNaturwell Healthcare helps international audiences explore health-service options in Türkiye in a structured way. We would simply like to understand whether an introductory conversation could be relevant for ${lead.companyName}.\n\nWould you be open to a 20-minute introductory call in the next two weeks?\n\nKind regards,\nNaturwell Healthcare\ninfo@naturwell.com.tr`;
  return { id: randomUUID(), leadId: lead.id, campaignId: campaign.id, language, subjectOptions: subjects, body, evidenceIds: personalized.evidenceIds, status: "draft", createdAt: new Date().toISOString() };
}

