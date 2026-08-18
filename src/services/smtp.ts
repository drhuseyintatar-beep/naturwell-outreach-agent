import { randomUUID } from "node:crypto";
import { env } from "../config/env.js";
import type { EmailDraft, Lead, SendLog } from "../domain/models.js";
import type { InMemorySafetyRepository } from "../repositories/in-memory.js";

export class SmtpSender {
  constructor(private readonly safety: InMemorySafetyRepository) {}

  async sendApprovedDraft(draft: EmailDraft, lead: Lead, subject: string): Promise<SendLog> {
    const recipient = lead.contacts.find((contact) => contact.email)?.email;
    const now = new Date().toISOString();
    const base = {
      id: randomUUID(),
      draftId: draft.id,
      leadId: lead.id,
      recipient: recipient ?? "",
      mode: env.smtpTestMode ? ("test" as const) : ("live" as const),
      createdAt: now,
    };
    if (draft.status !== "approved") return this.save({ ...base, status: "blocked", errorCode: "APPROVAL_REQUIRED" });
    if (!recipient) return this.save({ ...base, status: "blocked", errorCode: "RECIPIENT_MISSING" });
    if (this.safety.isSuppressed(recipient)) return this.save({ ...base, status: "blocked", errorCode: "SUPPRESSED" });
    if (env.smtpTestMode) return this.save({ ...base, status: "simulated" });
    if (!env.smtpPassword) return this.save({ ...base, status: "blocked", errorCode: "SMTP_PASSWORD_MISSING" });

    try {
      const nodemailer = await import("nodemailer");
      const transport = nodemailer.default.createTransport({
        host: env.smtpHost,
        port: env.smtpPort,
        secure: env.smtpSecure,
        auth: { user: env.smtpUser, pass: env.smtpPassword },
      });
      const result = await transport.sendMail({ from: env.smtpFrom, to: recipient, subject, text: draft.body });
      return this.save({ ...base, status: "sent", providerMessageId: result.messageId });
    } catch {
      return this.save({ ...base, status: "failed", errorCode: "SMTP_SEND_FAILED" });
    }
  }

  private save(log: SendLog): SendLog {
    this.safety.addSendLog(log);
    return log;
  }
}
