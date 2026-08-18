export type MarketCode = "DE" | string;
export type LanguageCode = "de" | "en" | "tr" | string;

export interface PublicEvidence {
  sourceUrl: string;
  capturedAt: string;
  excerpt: string;
  field: "company" | "service" | "audience" | "language" | "contact";
}

export interface Contact {
  fullName?: string;
  role?: string;
  email?: string;
  publicProfileUrl?: string;
}

export interface Lead {
  id: string;
  companyName: string;
  websiteUrl: string;
  market: MarketCode;
  sector: string;
  services: string[];
  targetAudience?: string;
  contacts: Contact[];
  websiteLanguages: LanguageCode[];
  communicationLanguage?: LanguageCode;
  evidence: PublicEvidence[];
  createdAt: string;
  updatedAt: string;
}

export interface Campaign {
  id: string;
  name: string;
  market: MarketCode;
  defaultLanguage: LanguageCode;
  status: "draft" | "active" | "paused" | "completed";
  leadIds: string[];
  createdAt: string;
}

export interface ScoreBreakdown {
  marketFit: number;
  serviceFit: number;
  evidenceQuality: number;
  contactReadiness: number;
  total: number;
  rationale: string[];
}

export interface EmailDraft {
  id: string;
  leadId: string;
  campaignId: string;
  language: LanguageCode;
  subjectOptions: string[];
  body: string;
  evidenceIds: string[];
  status: "draft" | "approved" | "rejected" | "sent";
  createdAt: string;
  approvedAt?: string;
  approvedBy?: string;
}

export interface SendLog {
  id: string;
  draftId: string;
  leadId: string;
  recipient: string;
  mode: "test" | "live";
  status: "simulated" | "sent" | "failed" | "blocked";
  providerMessageId?: string;
  errorCode?: string;
  createdAt: string;
}

export interface SuppressionEntry {
  email: string;
  reason: "opt_out" | "manual" | "bounce" | "legal";
  createdAt: string;
}
