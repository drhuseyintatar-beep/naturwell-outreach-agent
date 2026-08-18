from __future__ import annotations

import ipaddress
import re
import socket
import urllib.parse
from html import unescape
from html.parser import HTMLParser
from typing import Any, Callable
import urllib.robotparser

from .models import Evidence


# --- URL Utilities ---
TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "gclid",
    "fbclid",
    "msclkid",
    "ref",
    "source",
}


def normalize_url(url: str, preserve_query: bool = False) -> str:
    """Canonical URL normalization suitable for HTTP fetching and candidate tracking.
    
    - Normalizes scheme to http/https.
    - Strips fragment (#...).
    - Normalizes host (lowercase, strips www and default ports 80/443).
    - Removes common tracking query parameters if preserve_query is False.
    """
    if not url:
        return ""
    cleaned = url.strip()
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", cleaned):
        cleaned = "https://" + cleaned

    parts = urllib.parse.urlsplit(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValueError(f"UNSUPPORTED_SCHEME: {scheme}")

    netloc = parts.netloc.lower()
    # Strip userinfo if present
    if "@" in netloc:
        netloc = netloc.split("@")[-1]

    # Normalize default ports
    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]

    # Strip www.
    if netloc.startswith("www."):
        netloc = netloc[4:]

    # Clean path
    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    # Filter query parameters
    query = ""
    if parts.query:
        if preserve_query:
            query = parts.query
        else:
            q_pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            filtered = [(k, v) for k, v in q_pairs if k.lower() not in TRACKING_PARAMS]
            if filtered:
                query = urllib.parse.urlencode(filtered)

    return urllib.parse.urlunsplit((scheme, netloc, path, query, ""))


# --- SSRF Validator ---
FORBIDDEN_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "metadata.internal",
    "instance-data",
}


def is_ip_allowed(ip_str: str) -> bool:
    """Verify that an IP address is a public, globally-routable address."""
    try:
        ip = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False

    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    ):
        return False

    # Additional cloud metadata protection (169.254.169.254)
    if isinstance(ip, ipaddress.IPv4Address):
        if str(ip).startswith("169.254.") or str(ip).startswith("127.") or str(ip).startswith("10.") or str(ip).startswith("192.168."):
            return False

    return True


def validate_target_url(url: str, resolver: Callable[[str], list[str]] | None = None) -> str:
    """Validate that the target URL does not target private networks or cloud metadata (SSRF protection)."""
    norm_url = normalize_url(url, preserve_query=True)
    parts = urllib.parse.urlsplit(norm_url)
    hostname = parts.hostname or ""

    if not hostname or hostname in FORBIDDEN_HOSTNAMES or hostname.endswith(".local") or hostname.endswith(".internal"):
        raise ValueError(f"SSRF_BLOCKED_HOST: {hostname}")

    # Check direct IP addresses
    try:
        ip_obj = ipaddress.ip_address(hostname)
        if not is_ip_allowed(str(ip_obj)):
            raise ValueError(f"SSRF_BLOCKED_IP: {hostname}")
        return norm_url
    except ValueError as exc:
        if "SSRF_BLOCKED" in str(exc):
            raise

    # Resolve domain name and check all resolved IPs
    if resolver is None:
        try:
            addr_info = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
            resolved_ips = list({info[4][0] for info in addr_info})
        except Exception as exc:
            raise ValueError(f"DNS_RESOLUTION_FAILED: {hostname}") from exc
    else:
        resolved_ips = resolver(hostname)

    if not resolved_ips:
        raise ValueError(f"NO_IP_RESOLVED: {hostname}")

    for ip_str in resolved_ips:
        if not is_ip_allowed(ip_str):
            raise ValueError(f"SSRF_BLOCKED_RESOLVED_IP: {hostname} -> {ip_str}")

    return norm_url


# --- HTML Content Extractor (Zero JavaScript / Safe Parser) ---
class SafeTextExtractor(HTMLParser):
    """Pure Python HTML parser that safely strips scripts, styles, and extracts clean text & links."""

    def __init__(self) -> None:
        super().__init__()
        self._ignore_stack: list[str] = []
        self._text_chunks: list[str] = []
        self.links: list[tuple[str, str]] = []  # (href, text)
        self._current_link_href: str | None = None
        self._current_link_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg", "iframe", "object", "embed"}:
            self._ignore_stack.append(t)
        elif t == "br":
            self._text_chunks.append("\n")
        elif t == "a":
            href = dict(attrs).get("href")
            if href:
                self._current_link_href = href
                self._current_link_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style", "noscript", "svg", "iframe", "object", "embed"}:
            if self._ignore_stack and self._ignore_stack[-1] == t:
                self._ignore_stack.pop()
        elif t == "a" and self._current_link_href:
            link_text = " ".join("".join(self._current_link_text).split())
            self.links.append((self._current_link_href, link_text))
            self._current_link_href = None
            self._current_link_text = []
        elif t in {"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "br", "section", "article"}:
            self._text_chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._ignore_stack:
            text = unescape(data)
            self._text_chunks.append(text)
            if self._current_link_href is not None:
                self._current_link_text.append(text)

    def get_text(self) -> str:
        raw = "".join(self._text_chunks)
        # Normalize whitespace while preserving paragraphs
        lines = [re.sub(r"[ \t]+", " ", line).strip() for line in raw.splitlines()]
        return "\n".join([line for line in lines if line])


# --- RobotsGuard ---
class RobotsGuard:
    """Deterministic robots.txt guard adhering to crawl rules and failing closed on invalid states."""

    def __init__(self, user_agent: str = "NaturwellOutreachBot"):
        self.user_agent = user_agent
        self._parsers: dict[str, urllib.robotparser.RobotFileParser] = {}

    def set_robots_content(self, base_url: str, robots_txt_content: str | None) -> None:
        """Feed robots.txt content explicitly (used in tests and cached responses)."""
        domain = urllib.parse.urlsplit(base_url).netloc.lower()
        parser = urllib.robotparser.RobotFileParser()
        if robots_txt_content is not None:
            parser.parse(robots_txt_content.splitlines())
        else:
            # When robots.txt is missing/forbidden, fail-closed for safety
            parser.disallow_all = True
        self._parsers[domain] = parser

    def is_allowed(self, target_url: str, default_allow: bool = False) -> bool:
        """Check if target_url is allowed to be crawled."""
        parts = urllib.parse.urlsplit(target_url)
        domain = parts.netloc.lower()

        if domain not in self._parsers:
            if default_allow:
                return True
            # Fail closed when robots policy is unknown
            return False

        parser = self._parsers[domain]
        if getattr(parser, "disallow_all", False):
            return False

        return parser.can_fetch(self.user_agent, target_url)


# --- Email Extractor & Anti-Obfuscation ---
REJECTED_EMAIL_PREFIXES = {
    "abuse@",
    "webmaster@",
    "noreply@",
    "no-reply@",
    "wix@",
    "wordpress@",
    "privacy@",
    "datenschutz@",
    "hostmaster@",
    "postmaster@",
    "admin@",
    "root@",
    "support@wix.com",
}


def deobfuscate_text(text: str) -> str:
    """Convert common email obfuscations like [at], (at), [dot], (dot) into standard email format."""
    s = text
    s = re.sub(r"\s*\[\s*at\s*\]\s*", "@", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*\(\s*at\s*\)\s*", "@", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*\[\s*dot\s*\]\s*", ".", s, flags=re.IGNORECASE)
    s = re.sub(r"\s*\(\s*dot\s*\)\s*", ".", s, flags=re.IGNORECASE)
    return s


def extract_emails(text: str, links: list[tuple[str, str]] | None = None) -> list[str]:
    """Extract valid, de-obfuscated prospect emails, rejecting generic platform addresses."""
    found: set[str] = set()

    # 1. Check mailto: links
    if links:
        for href, _ in links:
            if href.lower().startswith("mailto:"):
                raw_mail = href[7:].split("?")[0].strip()
                if "@" in raw_mail:
                    found.add(raw_mail.lower())

    # 2. Check deobfuscated text
    cleaned_text = deobfuscate_text(text)
    pattern = r"[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+"
    matches = re.findall(pattern, cleaned_text)
    for m in matches:
        m_clean = m.strip(".,;:()[]{}'\"").lower()
        if "@" in m_clean and "." in m_clean.split("@")[-1]:
            found.add(m_clean)

    # 3. Filter out generic / administrative emails
    prospect_emails: list[str] = []
    for email in sorted(found):
        if any(email.startswith(prefix) for prefix in REJECTED_EMAIL_PREFIXES):
            continue
        if any(email.endswith(f"@{domain}") for domain in ["wix.com", "wordpress.com", "squarespace.com", "shopify.com"]):
            continue
        prospect_emails.append(email)

    return prospect_emails


# --- Impressum Parser ---
GERMAN_LEGAL_FORMS = [
    "GmbH & Co. KG",
    "GmbH",
    "AG",
    "UG (haftungsbeschränkt)",
    "UG",
    "e.K.",
    "e.V.",
    "KG",
    "OHG",
    "GbR",
]

HEADER_NOISE_WORDS = {
    "impressum",
    "angaben",
    "gemäß",
    "tmg",
    "ddg",
    "hinweise",
    "rechtliche",
    "kontakt",
    "über",
    "uns",
    "-",
    ":",
}


class ImpressumParser:
    """Extracts German legal corporate information (TMG/DDG § 5) from Impressum or Kontakt pages."""

    def parse(self, html: str, base_url: str) -> dict[str, Any]:
        extractor = SafeTextExtractor()
        extractor.feed(html)
        text = extractor.get_text()
        links = extractor.links

        result: dict[str, Any] = {
            "company_name": None,
            "legal_form": None,
            "contact_name": None,
            "contact_email": None,
            "phone": None,
            "address": None,
            "raw_text_length": len(text),
        }

        # 1. Legal form & company name
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        for line in lines:
            for form in GERMAN_LEGAL_FORMS:
                escaped_form = re.escape(form)
                match = re.search(rf"((?:[A-ZÄÖÜ0-9][A-Za-z0-9ÄÖÜäöüß\.\,\-\&]+\s+)+{escaped_form})(?:\s|$|[\.\,\;])", line)
                if match:
                    raw_comp = match.group(1).strip()
                    words = raw_comp.split()
                    while words and words[0].lower().rstrip("-:.,") in HEADER_NOISE_WORDS:
                        words.pop(0)
                    if words:
                        result["company_name"] = " ".join(words)
                        result["legal_form"] = form
                        break
            if result["company_name"]:
                break

        # Fallback if line-by-line didn't match
        if not result["company_name"]:
            for form in GERMAN_LEGAL_FORMS:
                escaped_form = re.escape(form)
                comp_match = re.search(
                    rf"((?:[A-ZÄÖÜ0-9][A-Za-z0-9ÄÖÜäöüß\.\,\-\&]+\s+)+{escaped_form})(?:\s|$|[\.\,\;])",
                    text,
                )
                if comp_match:
                    raw_comp = comp_match.group(1).strip()
                    words = raw_comp.split()
                    while words and words[0].lower().rstrip("-:.,") in HEADER_NOISE_WORDS:
                        words.pop(0)
                    if words:
                        result["company_name"] = " ".join(words)
                        result["legal_form"] = form
                        break

        # 2. Contact Person / Geschäftsführer / Vorstand / Inhaber
        # Use [ \t]+ for within-line tokens so we never accidentally grab words from subsequent lines
        officer_pattern = re.compile(
            r"(?:Geschäftsführer(?:in)?|Geschäftsführung|Inhaber(?:in)?|Vorstand|Vertreten durch|Vertretungsberechtigt)[\:\-]?[ \t]*(?:\n[ \t]*)?((?:(?:Dr\.|Prof\.\s+Dr\.|Prof\.)[ \t]+)?[A-ZÄÖÜ][a-zäöüß]+(?:[ \t]+(?:von|van|zu|vom|der|de|[A-ZÄÖÜ][a-zäöüß]+)){1,3})",
            re.MULTILINE,
        )
        officer_match = officer_pattern.search(text)
        if officer_match:
            result["contact_name"] = officer_match.group(1).strip()
        else:
            # Standalone Dr. / Prof. titles
            title_match = re.search(
                r"\b((?:Dr\.|Prof\.\s+Dr\.|Prof\.)[ \t]+[A-ZÄÖÜ][a-zäöüß]+(?:[ \t]+(?:von|van|zu|vom|der|de|[A-ZÄÖÜ][a-zäöüß]+)){1,2})\b",
                text,
            )
            if title_match:
                result["contact_name"] = title_match.group(1).strip()

        # 3. Contact Email
        emails = extract_emails(text, links)
        if emails:
            result["contact_email"] = emails[0]

        # 4. Phone
        phone_match = re.search(
            r"(?:Tel(?:efon)?|Phone|Fon)[\s\:\.\-]+(\+?[0-9\s\/\(\)\-]{7,25})",
            text,
            re.IGNORECASE,
        )
        if phone_match:
            result["phone"] = " ".join(phone_match.group(1).split())

        # 5. Address (PLZ + City)
        addr_match = re.search(
            r"([A-ZÄÖÜ][a-zäöüß\s\.\-]+\s+[0-9]+[a-z]?[\s\,\n]+[0-9]{5}\s+[A-ZÄÖÜ][a-zäöüß]+)",
            text,
        )
        if addr_match:
            result["address"] = " ".join(addr_match.group(1).split())

        return result


# --- Evidence Scraper ---
HEALTHCARE_KEYWORDS = [
    ("Patientenvermittlung", "service"),
    ("Medizintourismus", "service"),
    ("Rehabilitation", "service"),
    ("Reha", "service"),
    ("Fachklinik", "service"),
    ("Auslandsbehandlung", "service"),
    ("Gesundheitsreisen", "service"),
    ("Kooperation", "service"),
    ("Patientenkoordination", "service"),
    ("Medical Travel", "service"),
    ("international patients", "audience"),
    ("Kuraufenthalt", "service"),
    ("Gesundheitstourismus", "service"),
    ("Vorsorge", "service"),
]


class EvidenceScraper:
    """Extracts verifiable Evidence objects only from contextual text, without manufacturing claims."""

    def extract_evidence(self, html: str, source_url: str, max_items: int = 5) -> list[Evidence]:
        extractor = SafeTextExtractor()
        extractor.feed(html)
        text = extractor.get_text()

        evidence_list: list[Evidence] = []
        seen_excerpts: set[str] = set()

        for kw, field in HEALTHCARE_KEYWORDS:
            # Case-insensitive search
            pattern = re.compile(rf"([^\n.?!]{{0,80}}\b{re.escape(kw)}\b[^\n.?!]{{0,120}}[\.?!]?)", re.IGNORECASE)
            matches = pattern.findall(text)
            for m in matches:
                clean_excerpt = " ".join(m.split()).strip()
                if len(clean_excerpt) >= 20 and clean_excerpt not in seen_excerpts:
                    seen_excerpts.add(clean_excerpt)
                    evidence_list.append(
                        Evidence(
                            source_url=source_url,
                            excerpt=clean_excerpt,
                            field=field,  # type: ignore
                        )
                    )
                    if len(evidence_list) >= max_items:
                        return evidence_list

        return evidence_list


# --- Safe HTTP Fetcher ---
class SafeHttpFetcher:
    """SSRF-protected, size-limited, timeout-bounded HTTP client."""

    MAX_BYTES = 1024 * 1024  # 1 MB
    ALLOWED_CONTENT_TYPES = {"text/html", "application/xhtml+xml", "text/plain"}

    def __init__(
        self,
        user_agent: str = "NaturwellOutreachBot/2.0 (+https://naturwell.com.tr/bot; bot@naturwell.com.tr)",
        connect_timeout: float = 5.0,
        read_timeout: float = 10.0,
        transport: Callable[[str, dict[str, str], float], tuple[bytes, int, str]] | None = None,
        dns_resolver: Callable[[str], list[str]] | None = None,
    ):
        self.user_agent = user_agent
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self._transport = transport
        self._dns_resolver = dns_resolver

    def fetch(self, url: str) -> tuple[str | None, int, str]:
        """Fetch URL with SSRF validation, content-type checks, and payload size limit.
        
        Returns:
            (html_text_or_none, status_code, content_type)
        """
        # 1. SSRF Validation BEFORE any connection attempt
        valid_url = validate_target_url(url, resolver=self._dns_resolver)

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9",
        }

        # 2. Execute transport
        if self._transport is not None:
            raw_bytes, status_code, ctype = self._transport(valid_url, headers, self.read_timeout)
        else:
            # Default python standard library urllib with strict limits
            req = urllib.request.Request(valid_url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=self.read_timeout) as resp:
                    status_code = resp.status
                    ctype = resp.headers.get_content_type() or "text/html"
                    raw_bytes = resp.read(self.MAX_BYTES + 1)
            except Exception as exc:
                return None, 500, f"FETCH_ERROR: {exc}"

        # 3. Content-Type validation
        base_ctype = ctype.split(";")[0].strip().lower()
        if base_ctype not in self.ALLOWED_CONTENT_TYPES:
            return None, status_code, f"UNSUPPORTED_CONTENT_TYPE: {base_ctype}"

        # 4. Size validation
        if len(raw_bytes) > self.MAX_BYTES:
            return None, status_code, "PAYLOAD_TOO_LARGE"

        # 5. Decode text safely
        try:
            html_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            try:
                html_text = raw_bytes.decode("latin-1")
            except Exception:
                return None, status_code, "DECODING_ERROR"

        return html_text, status_code, base_ctype
