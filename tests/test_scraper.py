from __future__ import annotations

import unittest
from naturwell.scraper import (
    EvidenceScraper,
    ImpressumParser,
    RobotsGuard,
    SafeHttpFetcher,
    extract_emails,
    normalize_url,
    validate_target_url,
)


class ScraperTests(unittest.TestCase):
    """Offline test suite for SSRF, RobotsGuard, Impressum parsing, and Evidence extraction."""

    # 1. SSRF Protection Tests
    def test_01_ssrf_private_and_loopback_ips_blocked(self) -> None:
        blocked_targets = [
            "http://127.0.0.1/test",
            "http://127.0.0.2:8080/admin",
            "http://localhost/secret",
            "https://localhost:443/status",
            "http://10.0.0.1/private",
            "http://10.255.255.255/api",
            "http://172.16.0.1/internal",
            "http://172.31.255.255/cloud",
            "http://192.168.0.1/router",
            "http://192.168.1.100:8000/info",
            "http://169.254.169.254/latest/meta-data/",
            "http://0.0.0.0:80/",
        ]
        for target in blocked_targets:
            with self.assertRaises(ValueError, msg=f"Should block {target}") as ctx:
                validate_target_url(target)
            self.assertTrue(
                "SSRF_BLOCKED" in str(ctx.exception),
                f"Expected SSRF_BLOCKED for {target}, got {ctx.exception}",
            )

    # 2. Public URL Accepted with Mock DNS Resolver
    def test_02_public_url_accepted(self) -> None:
        def mock_resolver(host: str) -> list[str]:
            if host == "naturwell-partner.de":
                return ["194.25.0.1"]  # Public IP
            return ["127.0.0.1"]

        valid = validate_target_url("https://naturwell-partner.de/about", resolver=mock_resolver)
        self.assertEqual(valid, "https://naturwell-partner.de/about")

        # Rebinding to private IP blocked
        with self.assertRaises(ValueError):
            validate_target_url("https://private-rebind.de", resolver=lambda h: ["192.168.1.1"])

    # 3. RobotsGuard Tests
    def test_03_robots_guard_rules_and_fail_closed(self) -> None:
        guard = RobotsGuard(user_agent="NaturwellOutreachBot")
        robots_txt = """
User-agent: *
Disallow: /impressum
Disallow: /admin/
Allow: /services
"""
        guard.set_robots_content("https://example.de", robots_txt)

        # Disallowed path
        self.assertFalse(guard.is_allowed("https://example.de/impressum"))
        self.assertFalse(guard.is_allowed("https://example.de/admin/settings"))

        # Allowed path
        self.assertTrue(guard.is_allowed("https://example.de/services"))
        self.assertTrue(guard.is_allowed("https://example.de/kontakt"))

        # Robots.txt unavailable -> Fail closed by default
        guard.set_robots_content("https://unknown-site.de", None)
        self.assertFalse(guard.is_allowed("https://unknown-site.de/services"))

    # 4. Impressum Parsing: GmbH + Geschäftsführer
    def test_04_impressum_gmbh_parsing(self) -> None:
        html_fixture = """
<!DOCTYPE html>
<html>
<head><title>Impressum - Bavaria Health Care GmbH</title></head>
<body>
    <h1>Impressum</h1>
    <p>Angaben gemäß § 5 TMG:</p>
    <p>Bavaria Health Care GmbH<br>
    Maximilianstraße 12<br>
    80539 München</p>
    <p>Vertreten durch den Geschäftsführer:<br>
    Dr. Wolfgang von Berg</p>
    <p>Kontakt:<br>
    Telefon: +49 (0) 89 1234567<br>
    E-Mail: kontakt@bavaria-health.de</p>
    <script>alert('malicious js')</script>
</body>
</html>
"""
        parser = ImpressumParser()
        info = parser.parse(html_fixture, "https://bavaria-health.de/impressum")
        self.assertEqual(info["legal_form"], "GmbH")
        self.assertEqual(info["company_name"], "Bavaria Health Care GmbH")
        self.assertEqual(info["contact_name"], "Dr. Wolfgang von Berg")
        self.assertEqual(info["contact_email"], "kontakt@bavaria-health.de")
        self.assertEqual(info["phone"], "+49 (0) 89 1234567")

    # 5. Impressum Parsing: AG + Vorstand & Einzelunternehmen + Inhaber
    def test_05_impressum_ag_and_inhaber_parsing(self) -> None:
        # AG Fixture
        ag_html = """
        <div>
            <h2>Rechtliche Hinweise</h2>
            <p>Hanseatic Medical Services AG</p>
            <p>Vorstand: Klaus Dieter Schmidt</p>
            <p>E-Mail: info@hanseatic-ag.de</p>
        </div>
        """
        parser = ImpressumParser()
        ag_info = parser.parse(ag_html, "https://hanseatic-ag.de")
        self.assertEqual(ag_info["legal_form"], "AG")
        self.assertEqual(ag_info["company_name"], "Hanseatic Medical Services AG")
        self.assertEqual(ag_info["contact_name"], "Klaus Dieter Schmidt")
        self.assertEqual(ag_info["contact_email"], "info@hanseatic-ag.de")

        # Inhaber Fixture
        inhaber_html = """
        <div>
            <p>Alpen Kurberatung e.K.</p>
            <p>Inhaber: Maximilian Hofer</p>
            <p>E-Mail: info@alpen-kur.de</p>
        </div>
        """
        inhaber_info = parser.parse(inhaber_html, "https://alpen-kur.de")
        self.assertEqual(inhaber_info["legal_form"], "e.K.")
        self.assertEqual(inhaber_info["contact_name"], "Maximilian Hofer")

    # 6. Email Extraction & Anti-Obfuscation
    def test_06_email_extraction_and_deobfuscation(self) -> None:
        text_samples = """
        Direkter Kontakt: info@partner.de
        Alternative: kontakt [at] partner.de
        Obfuscated: support (at) partner (dot) de
        Webmaster: webmaster@partner.de
        Abuse: abuse@partner.de
        Noreply: noreply@partner.de
        """
        links = [
            ("mailto:kooperation@partner.de?subject=Partner", "Kooperation"),
            ("https://wix.com", "Wix"),
        ]
        emails = extract_emails(text_samples, links)

        self.assertIn("info@partner.de", emails)
        self.assertIn("kontakt@partner.de", emails)
        self.assertIn("support@partner.de", emails)
        self.assertIn("kooperation@partner.de", emails)

        # Verify generic / administrative emails are filtered out
        self.assertNotIn("webmaster@partner.de", emails)
        self.assertNotIn("abuse@partner.de", emails)
        self.assertNotIn("noreply@partner.de", emails)

    # 7. Evidence Extraction
    def test_07_evidence_extraction(self) -> None:
        relevant_html = """
        <html>
        <body>
            <h1>Willkommen bei Vitality Travel</h1>
            <p>Wir bieten spezialisierte Patientenvermittlung und erstklassige Fachklinik Betreuung für internationale Gäste.</p>
            <p>Unsere Angebote im Bereich Rehabilitation und Kuraufenthalt verbinden moderne Medizin mit ganzheitlicher Erholung.</p>
            <p>Unsere Kooperation mit Kliniken in der Türkei und im Mittelmeerraum ermöglicht attraktive Optionen.</p>
        </body>
        </html>
        """
        scraper = EvidenceScraper()
        evidence_list = scraper.extract_evidence(relevant_html, "https://vitality-travel.de/services")
        self.assertGreaterEqual(len(evidence_list), 2)
        for e in evidence_list:
            self.assertEqual(e.source_url, "https://vitality-travel.de/services")
            self.assertGreaterEqual(len(e.excerpt), 20)

        # Irrelevant text produces no evidence
        irrelevant_html = "<html><body><p>Wir verkaufen Reifen, Autoteile und Werkzeuge für Werkstätten.</p></body></html>"
        empty_evidence = scraper.extract_evidence(irrelevant_html, "https://autoteile.de")
        self.assertEqual(len(empty_evidence), 0)

    # 8. Payload Limit & Content-Type Protection
    def test_08_payload_limit_and_content_type(self) -> None:
        def mock_dns(host: str) -> list[str]:
            return ["194.25.0.1"]

        # Payload over 1MB rejected
        oversized_bytes = b"A" * (1024 * 1024 + 100)
        fetcher = SafeHttpFetcher(
            dns_resolver=mock_dns,
            transport=lambda url, headers, timeout: (oversized_bytes, 200, "text/html"),
        )
        html, status, err = fetcher.fetch("https://large-page.de")
        self.assertIsNone(html)
        self.assertEqual(err, "PAYLOAD_TOO_LARGE")

        # Unsupported Content-Type rejected
        pdf_fetcher = SafeHttpFetcher(
            dns_resolver=mock_dns,
            transport=lambda url, headers, timeout: (b"%PDF-1.4", 200, "application/pdf"),
        )
        html, status, err = pdf_fetcher.fetch("https://document.de/file.pdf")
        self.assertIsNone(html)
        self.assertIn("UNSUPPORTED_CONTENT_TYPE", err)

    # 9. URL Normalization
    def test_09_url_normalization(self) -> None:
        test_cases = [
            ("HTTP://WWW.Partner-DE.de:80/path/?utm_source=google&ref=123#frag", "http://partner-de.de/path"),
            ("https://partner.de:443/services?valid_param=1", "https://partner.de/services?valid_param=1"),
            ("example.de/subpage/", "https://example.de/subpage"),
            ("https://www.example.de/", "https://example.de/"),
        ]
        for raw, expected in test_cases:
            norm = normalize_url(raw)
            self.assertEqual(norm, expected, f"Failed for {raw}")

    # 10. Security: Zero Script Execution
    def test_10_security_zero_script_execution(self) -> None:
        xss_html = """
        <html>
        <head><script>window.pwned = true; alert(document.cookie);</script></head>
        <body>
            <style>body { background: red; }</style>
            <h1>MediReha Berlin GmbH</h1>
            <p>Geschäftsführer: Thomas Müller</p>
            <p>Rehabilitation und Vorsorge Programme für Partner.</p>
        </body>
        </html>
        """
        parser = ImpressumParser()
        info = parser.parse(xss_html, "https://medireha.de/impressum")
        self.assertEqual(info["company_name"], "MediReha Berlin GmbH")
        self.assertEqual(info["contact_name"], "Thomas Müller")


if __name__ == "__main__":
    unittest.main()
