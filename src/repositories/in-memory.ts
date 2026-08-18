import type { SendLog, SuppressionEntry } from "../domain/models.js";

export class InMemorySafetyRepository {
  readonly sendLogs: SendLog[] = [];
  readonly suppressions: SuppressionEntry[] = [];
  isSuppressed(email: string): boolean { return this.suppressions.some((item) => item.email.toLowerCase() === email.toLowerCase()); }
  addSuppression(entry: SuppressionEntry): void { if (!this.isSuppressed(entry.email)) this.suppressions.push(entry); }
  addSendLog(log: SendLog): void { this.sendLogs.push(log); }
}

