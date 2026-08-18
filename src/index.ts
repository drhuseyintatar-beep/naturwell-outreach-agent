import { env } from "./config/env.js";

console.log(`Naturwell Outreach Agent initialized (SMTP test mode: ${env.smtpTestMode}).`);
console.log("No discovery, research, inbox reading, or external email delivery is run from this entry point.");

