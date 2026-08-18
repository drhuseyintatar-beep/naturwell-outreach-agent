import type { EmailDraft } from "../domain/models.js";

export function approveDraft(draft: EmailDraft, approvedBy: string): EmailDraft {
  if (draft.status !== "draft") throw new Error("Only a draft can be approved.");
  if (!approvedBy.trim()) throw new Error("An approving human must be recorded.");
  return { ...draft, status: "approved", approvedAt: new Date().toISOString(), approvedBy: approvedBy.trim() };
}

export function rejectDraft(draft: EmailDraft, rejectedBy: string, reason?: string): EmailDraft {
  if (draft.status === "sent") throw new Error("Cannot reject a sent draft.");
  if (!rejectedBy.trim()) throw new Error("A rejecting human must be recorded.");
  return { ...draft, status: "rejected" };
}
