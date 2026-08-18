try {
  // Use Node.js built-in .env loader if available
  if (typeof process.loadEnvFile === "function") {
    process.loadEnvFile();
  }
} catch {
  // Ignored if .env doesn't exist or is already loaded
}

const asBool = (value: string | undefined, fallback: boolean): boolean =>
  value === undefined ? fallback : value.toLowerCase() === "true";

export const env = {
  smtpHost: process.env.HOSTINGER_SMTP_HOST ?? process.env.SMTP_HOST ?? "smtp.hostinger.com",
  smtpPort: Number(process.env.HOSTINGER_SMTP_PORT ?? process.env.SMTP_PORT ?? 465),
  smtpSecure: asBool(process.env.SMTP_SECURE, true),
  smtpUser: process.env.HOSTINGER_EMAIL ?? process.env.SMTP_USER ?? "info@naturwell.com.tr",
  smtpPassword: process.env.HOSTINGER_EMAIL_PASSWORD ?? process.env.SMTP_PASSWORD,
  smtpFrom: process.env.SMTP_FROM ?? "Naturwell Healthcare <info@naturwell.com.tr>",
  smtpTestMode: asBool(process.env.TEST_MODE ?? process.env.SMTP_TEST_MODE, true),
};
