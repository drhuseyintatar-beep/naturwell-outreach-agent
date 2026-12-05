from __future__ import annotations

import ipaddress
import re
import socket
import urllib.parse
from html import unescape
from html.parser import HTMLParser
from typing import Any, Callable
import urllib.robotparser

import httpcore
import httpx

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


def _default_resolver(hostname: str) -> list[str]:
    addr_info = socket.getaddrinfo(hostname, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in addr_info))


class PinnedResolutionBackend(httpcore.SyncBackend):
    """httpcore network backend that validates the address it actually connects to.

    ``validate_target_url`` checks a hostname before the request, but the HTTP
    client would otherwise resolve it again when it connects. A DNS server that
    answers with a public IP first and a private one second (DNS rebinding)
    could then steer the request into the internal network. This backend
    resolves once, rejects the connection if any resolved address is not
    public, and connects to that same validated IP. TLS SNI and certificate
    checks still use the original hostname, because httpcore passes it to
    ``start_tls`` separately from the TCP connect.
    """

    def __init__(self, resolver: Callable[[str], list[str]] | None = None) -> None:
        self._resolver = resolver or _default_resolver

    def resolve_and_validate(self, host: str) -> list[str]:
        """Resolve ``host`` once and return every address, IPv4 first.

        Raises if any resolved address is not public, so a mixed answer can
        never be used to reach the internal network.
        """
        host = host.strip("[]")
        try:
            ipaddress.ip_address(host)
            candidates = [host]
        except ValueError:
            try:
                candidates = self._resolver(host)
            except Exception as exc:
                raise httpcore.ConnectError(f"DNS_RESOLUTION_FAILED: {host}") from exc
        if not candidates:
            raise httpcore.ConnectError(f"NO_IP_RESOLVED: {host}")
        for ip_str in candidates:
            if not is_ip_allowed(ip_str):
                raise httpcore.ConnectError(f"SSRF_BLOCKED_AT_CONNECT: {host} -> {ip_str}")
        # Many networks resolve IPv6 but cannot route it; try IPv4 first,
        # as the OS resolver-based client did before connections were pinned.
        return sorted(dict.fromkeys(candidates), key=lambda ip: ":" in ip)

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        last_error: Exception | None = None
        for pinned_ip in self.resolve_and_validate(host):
            try:
                return super().connect_tcp(
                    pinned_ip,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
        assert last_error is not None
        raise last_error


def build_pinned_transport(resolver: Callable[[str], list[str]] | None = None) -> httpx.HTTPTransport:
    """Return an httpx transport whose connections go through PinnedResolutionBackend.

    Fails closed: if the installed httpx/httpcore no longer exposes the pool's
    network backend, construction raises instead of silently losing the check.
    """
    transport = httpx.HTTPTransport(trust_env=False)
    pool = getattr(transport, "_pool", None)
    if pool is None or not hasattr(pool, "_network_backend"):
        raise RuntimeError("PINNED_TRANSPORT_UNSUPPORTED: httpx/httpcore internals changed")
    pool._network_backend = PinnedResolutionBackend(resolver)
    return transport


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
    REDIRECT_STATUS_CODES = {301, 302, 303, 307, 308}
    DEFAULT_MAX_REDIRECTS = 5

    def __init__(
        self,
        user_agent: str = "NaturwellOutreachBot/2.0 (+https://naturwell.com.tr/bot; bot@naturwell.com.tr)",
        connect_timeout: float = 5.0,
        read_timeout: float = 10.0,
        transport: Callable[[str, dict[str, str], float], tuple[Any, ...]] | None = None,
        dns_resolver: Callable[[str], list[str]] | None = None,
        max_redirects: int = DEFAULT_MAX_REDIRECTS,
        httpx_transport: httpx.BaseTransport | None = None,
    ):
        if int(max_redirects) < 0:
            raise ValueError("max_redirects cannot be negative.")
        self.user_agent = user_agent
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self._transport = transport
        self._dns_resolver = dns_resolver
        self.max_redirects = int(max_redirects)
        self._httpx_transport = httpx_transport

    def _perform_single_request(
        self,
        url: str,
        headers: dict[str, str],
    ) -> tuple[bytes | None, int, str, dict[str, str]]:
        """Execute one non-redirect-following HTTP GET hop."""
        if self._transport is not None:
            result = self._transport(url, headers, self.read_timeout)
            if len(result) == 3:
                raw_bytes, status_code, ctype = result
                return raw_bytes, status_code, ctype, {}
            if len(result) == 4:
                raw_bytes, status_code, ctype, resp_headers = result
                return raw_bytes, status_code, ctype, dict(resp_headers or {})
            raise ValueError("INVALID_TRANSPORT_RESPONSE")

        timeout = httpx.Timeout(self.read_timeout, connect=self.connect_timeout)
        transport = self._httpx_transport or build_pinned_transport(self._dns_resolver)
        with httpx.Client(
            follow_redirects=False,
            timeout=timeout,
            transport=transport,
            trust_env=False,
        ) as client:
            with client.stream("GET", url, headers=headers) as resp:
                status_code = resp.status_code
                ctype = resp.headers.get("content-type", "text/html") or "text/html"
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                if status_code in self.REDIRECT_STATUS_CODES:
                    return b"", status_code, ctype, resp_headers

                chunks: list[bytes] = []
                total_len = 0
                for chunk in resp.iter_bytes():
                    chunks.append(chunk)
                    total_len += len(chunk)
                    if total_len > self.MAX_BYTES:
                        break
                return b"".join(chunks), status_code, ctype, resp_headers

    def fetch(self, url: str) -> tuple[str | None, int, str]:
        """Fetch URL with per-hop SSRF validation, redirect limits, content-type checks, and size limit.

        Returns:
            (html_text_or_none, status_code, content_type)
        """
        # 1. SSRF Validation BEFORE any connection attempt
        current_url = validate_target_url(url, resolver=self._dns_resolver)

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9",
        }

        # 2. Execute single-hop requests with explicit redirect target SSRF re-validation
        redirects_followed = 0
        raw_bytes: bytes | None = None
        status_code = 500
        ctype = "text/html"

        while True:
            try:
                raw_bytes, status_code, ctype, resp_headers = self._perform_single_request(current_url, headers)
            except httpx.HTTPError as exc:
                return None, 500, f"FETCH_ERROR: {type(exc).__name__}: {exc}"

            if status_code in self.REDIRECT_STATUS_CODES:
                normalized_headers = {str(k).lower(): str(v) for k, v in resp_headers.items()}
                location = normalized_headers.get("location", "").strip()
                if not location:
                    raise ValueError(f"REDIRECT_MISSING_LOCATION: {status_code}")
                if redirects_followed >= self.max_redirects:
                    raise ValueError(f"TOO_MANY_REDIRECTS: exceeded max_redirects={self.max_redirects}")
                next_url = urllib.parse.urljoin(current_url, location)
                current_url = validate_target_url(next_url, resolver=self._dns_resolver)
                redirects_followed += 1
                continue
            break

        # 3. Content-Type validation
        base_ctype = ctype.split(";")[0].strip().lower()
        if base_ctype not in self.ALLOWED_CONTENT_TYPES:
            return None, status_code, f"UNSUPPORTED_CONTENT_TYPE: {base_ctype}"

        # 4. Size validation
        payload = raw_bytes if raw_bytes is not None else b""
        if len(payload) > self.MAX_BYTES:
            return None, status_code, "PAYLOAD_TOO_LARGE"

        # 5. Decode text safely
        try:
            html_text = payload.decode("utf-8")
        except UnicodeDecodeError:
            try:
                html_text = payload.decode("latin-1")
            except UnicodeDecodeError:
                return None, status_code, "DECODING_ERROR"

        return html_text, status_code, base_ctype
