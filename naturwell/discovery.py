from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .models import DiscoveryCandidate, Evidence
from .repository import Repository, now
from .scraper import (
    EvidenceScraper,
    ImpressumParser,
    RobotsGuard,
    SafeHttpFetcher,
    normalize_url,
    validate_target_url,
)
from .services import _get_field, score_lead


@dataclass
class SearchResult:
    """Standardized search provider result representation."""
    url: str
    title: str = ""
    snippet: str = ""
    source: str = ""
    query: str = ""
    market: str = "DE"


@dataclass
class DiscoveryMetrics:
    discovered_count: int = 0
    fetched_count: int = 0
    candidate_count: int = 0
    qualified_count: int = 0
    rejected_count: int = 0
    promoted_count: int = 0
    robots_blocked_count: int = 0
    ssrf_blocked_count: int = 0
    fetch_error_count: int = 0
    timeout_count: int = 0
    duplicate_count: int = 0
    queries_executed: int = 0
    search_results_received: int = 0
    unique_urls: int = 0
    rejection_summary: dict[str, int] = field(default_factory=dict)
    error_summary: dict[str, int] = field(default_factory=dict)
    search_provider_errors: dict[str, int] = field(default_factory=dict)

    def add_rejection(self, reason: str, count: int = 1) -> None:
        self.rejected_count += count
        self.rejection_summary[reason] = self.rejection_summary.get(reason, 0) + count

    def add_error(self, error_type: str, count: int = 1) -> None:
        self.error_summary[error_type] = self.error_summary.get(error_type, 0) + count

    def add_search_error(self, error_type: str, count: int = 1) -> None:
        self.search_provider_errors[error_type] = self.search_provider_errors.get(error_type, 0) + count
        self.add_error(error_type, count)


class DiscoveryAdapter(ABC):
    """Abstract provider adapter for prospect discovery."""

    @abstractmethod
    def discover(
        self,
        query: str,
        market: str = "DE",
        limit: int = 10,
        metrics: DiscoveryMetrics | None = None,
        **kwargs: Any,
    ) -> list[DiscoveryCandidate]:
        pass


class WebSearchProvider(ABC):
    """Abstract search provider for querying web search engines or public directories."""

    @abstractmethod
    def search(self, query: str, market: str = "DE", limit: int = 10) -> list[SearchResult] | list[str]:
        """Returns candidate prospect search results."""
        pass

    @abstractmethod
    def health(self) -> Any:
        """Returns provider health status."""
        pass


class MockWebSearchProvider(WebSearchProvider):
    """Deterministic, offline search provider mapping queries to simulated seed prospect SearchResults."""

    def __init__(self, search_index: dict[str, list[Any]] | None = None):
        self._index: dict[str, list[SearchResult]] = {}
        raw_index = search_index or {
            "default": [
                "https://bavaria-medical-travel.de",
                "https://hanseatic-health-bridge.de",
                "https://alpen-kur-reha.de",
            ]
        }
        for key, items in raw_index.items():
            parsed_items: list[SearchResult] = []
            for item in items:
                if isinstance(item, SearchResult):
                    parsed_items.append(item)
                elif isinstance(item, dict):
                    parsed_items.append(SearchResult(**item))
                elif isinstance(item, str):
                    parsed_items.append(
                        SearchResult(
                            url=item,
                            title=item.replace("https://", "").replace(".de", "").replace("-", " ").title(),
                            snippet=f"Simulated search snippet for {item}",
                            source="mock_search",
                        )
                    )
            self._index[key] = parsed_items

    def health(self) -> Any:
        from .provider_gateway import ProviderHealth
        return ProviderHealth(
            provider="mock",
            category="search",
            enabled=True,
            configured=True,
            available=True,
            state="healthy",
            circuit_state="CLOSED",
        )

    def search(self, query: str, market: str = "DE", limit: int = 10) -> list[SearchResult]:
        q_lower = (query or "").lower()
        matched: list[SearchResult] = []
        for key, items in self._index.items():
            if key.lower() in q_lower or q_lower in key.lower():
                matched = items
                break
        if not matched:
            matched = self._index.get("default", [])
        return [
            SearchResult(
                url=r.url,
                title=r.title,
                snippet=r.snippet,
                source=r.source or "mock_search",
                query=query,
                market=market.upper(),
            )
            for r in matched[:limit]
        ]


class LiveWebSearchProvider(WebSearchProvider):
    """Production-ready search provider for real web search APIs (Serper, Brave, or custom search endpoints).
    
    Adheres to strict safety boundaries:
    - Never generates artificial evidence or parsed HTML.
    - Fails closed if API key is missing or live discovery pilot is not authorized.
    - Never leaks credentials, tokens, or private URLs in error messages.
    - Classifies rate limits (HTTP 429) and server outages (5xx) as transient errors.
    """

    def __init__(
        self,
        api_key: str | None = None,
        search_url: str | None = None,
        timeout: float = 10.0,
        pilot_enabled: bool = True,
        transport: Any | None = None,
    ):
        self.api_key = (api_key or "").strip()
        self.search_url = (search_url or "").strip() or "https://google.serper.dev/search"
        self.timeout = max(1.0, float(timeout))
        self.pilot_enabled = pilot_enabled
        self.transport = transport

        if not self.api_key:
            raise ValueError("SEARCH_API_KEY_REQUIRED")
        if not self.pilot_enabled:
            raise ValueError("LIVE_PILOT_DISABLED")

    def health(self) -> Any:
        from .provider_gateway import ProviderHealth
        is_configured = bool(self.api_key and self.pilot_enabled)
        return ProviderHealth(
            provider="serper",
            category="search",
            enabled=self.pilot_enabled,
            configured=is_configured,
            available=is_configured,
            state="healthy" if is_configured else "failed",
            circuit_state="CLOSED",
        )

    def search(self, query: str, market: str = "DE", limit: int = 10) -> list[SearchResult]:
        if not query or not query.strip():
            return []

        bounded_limit = min(max(1, limit), 20)
        headers = {
            "X-API-KEY": self.api_key,
            "Content-Type": "application/json",
            "User-Agent": "NaturwellOutreachBot/2.0",
        }
        payload = json.dumps({
            "q": query.strip(),
            "gl": market.lower(),
            "hl": market.lower(),
            "num": bounded_limit,
        }).encode("utf-8")

        if self.transport is not None:
            status_code, resp_bytes = self.transport(self.search_url, headers, payload, self.timeout)
            if status_code == 429:
                raise RuntimeError("SEARCH_PROVIDER_RATE_LIMITED: 429")
            elif status_code in {500, 502, 503, 504}:
                raise TimeoutError(f"SEARCH_PROVIDER_SERVER_ERROR: {status_code}")
            elif status_code in {401, 403}:
                raise ValueError("SEARCH_PROVIDER_AUTH_FAILED")
            elif status_code != 200:
                raise RuntimeError(f"SEARCH_PROVIDER_HTTP_ERROR: {status_code}")
            try:
                data = json.loads(resp_bytes.decode("utf-8", errors="replace"))
            except Exception:
                raise RuntimeError("SEARCH_PROVIDER_INVALID_JSON_RESPONSE")
        else:
            req = urllib.request.Request(self.search_url, data=payload, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw_body = resp.read().decode("utf-8", errors="replace")
                    data = json.loads(raw_body)
            except urllib.error.HTTPError as exc:
                if exc.code == 429:
                    raise RuntimeError("SEARCH_PROVIDER_RATE_LIMITED: 429") from None
                elif exc.code in {500, 502, 503, 504}:
                    raise TimeoutError(f"SEARCH_PROVIDER_SERVER_ERROR: {exc.code}") from None
                elif exc.code in {401, 403}:
                    raise ValueError("SEARCH_PROVIDER_AUTH_FAILED") from None
                else:
                    raise RuntimeError(f"SEARCH_PROVIDER_HTTP_ERROR: {exc.code}") from None
            except (urllib.error.URLError, socket.timeout, TimeoutError):
                raise TimeoutError("SEARCH_PROVIDER_TIMEOUT") from None
            except json.JSONDecodeError:
                raise RuntimeError("SEARCH_PROVIDER_INVALID_JSON_RESPONSE") from None
            except Exception:
                raise RuntimeError("SEARCH_PROVIDER_REQUEST_FAILED") from None

        results: list[SearchResult] = []
        organic = data.get("organic", []) or data.get("results", []) or []
        for item in organic:
            link = item.get("link") or item.get("url") or ""
            if not link:
                continue
            title = item.get("title", "") or ""
            snippet = item.get("snippet", "") or item.get("description", "") or ""
            results.append(
                SearchResult(
                    url=link,
                    title=title,
                    snippet=snippet,
                    source="live_search_api",
                    query=query,
                    market=market.upper(),
                )
            )
            if len(results) >= bounded_limit:
                break

        return results


class DiscoveryQueryStrategy:
    """Deterministic curated search query strategy for healthcare and medical travel B2B discovery."""

    GERMAN_HEALTHCARE_QUERIES = [
        "Patientenvermittlung Deutschland Klinik",
        "Medizintourismus Deutschland",
        "international patients Germany clinic",
        "Reha international patients Deutschland",
        "Auslandsbehandlung Patienten Deutschland",
        "Patientenkoordination Klinik Deutschland",
        "Medical Travel Germany clinic",
    ]

    @classmethod
    def get_queries(cls, market: str = "DE", limit: int = 5) -> list[str]:
        if market.upper() == "DE":
            return cls.GERMAN_HEALTHCARE_QUERIES[:limit]
        return [
            f"medical tourism {market}",
            f"international patient coordination {market}",
            f"healthcare travel {market}",
        ][:limit]

    @classmethod
    def validate_query(cls, query: str, default_market: str = "DE") -> str:
        cleaned = (query or "").strip()
        if not cleaned:
            return cls.get_queries(default_market, limit=1)[0]
        return cleaned


def register_standard_search_providers(settings: Any | None = None) -> None:
    """Register standard search providers in the centralized ProviderRegistry."""
    from .provider_gateway import registry
    if not registry.get_search_provider("mock"):
        registry.register_search_provider("mock", MockWebSearchProvider())
    if settings is not None:
        effective_key = getattr(settings, "search_api_key", "")
        pilot_enabled = getattr(settings, "live_discovery_pilot", False) or getattr(settings, "search_provider_enabled", False)
        if effective_key and pilot_enabled:
            if not registry.get_search_provider("serper"):
                try:
                    live_p = LiveWebSearchProvider(
                        api_key=effective_key,
                        search_url=getattr(settings, "search_api_url", ""),
                        timeout=getattr(settings, "search_timeout", 10.0),
                        pilot_enabled=pilot_enabled,
                    )
                    registry.register_search_provider("serper", live_p)
                    registry.register_search_provider("live", live_p)
                except Exception:
                    pass


def get_search_provider(
    provider_type: str = "mock",
    settings: Any | None = None,
    api_key: str | None = None,
    search_url: str | None = None,
) -> WebSearchProvider:
    """Factory creating WebSearchProvider instances with fail-closed defaults."""
    register_standard_search_providers(settings)
    p_type = (provider_type or "mock").strip().lower()
    if p_type == "mock":
        return MockWebSearchProvider()
    elif p_type in {"live", "serper", "brave", "custom"}:
        effective_key = (
            api_key
            or (getattr(settings, "search_api_key", None) if settings else None)
            or os.getenv("NATURWELL_SEARCH_API_KEY", "")
        )
        effective_url = (
            search_url
            or (getattr(settings, "search_api_url", None) if settings else None)
            or os.getenv("SEARCH_API_URL", "")
        )
        timeout = getattr(settings, "search_timeout", 10.0) if settings else 10.0
        pilot_enabled = (
            (getattr(settings, "live_discovery_pilot", False) if settings else False)
            or (getattr(settings, "search_provider_enabled", False) if settings else False)
            or os.getenv("LIVE_DISCOVERY_PILOT", "").strip().lower() in {"1", "true", "yes", "on"}
        )
        return LiveWebSearchProvider(
            api_key=effective_key,
            search_url=effective_url,
            timeout=timeout,
            pilot_enabled=pilot_enabled,
        )
    else:
        raise ValueError(f"UNKNOWN_SEARCH_PROVIDER: {provider_type}")


def get_search_gateway(settings: Any, repo: Any | None = None) -> Any:
    """Factory creating WebSearchGateway protecting search invocations."""
    register_standard_search_providers(settings)
    from .provider_gateway import WebSearchGateway
    return WebSearchGateway(settings=settings, repo=repo)


class MockPublicDirectoryAdapter(DiscoveryAdapter):
    """Safe, deterministic public directory provider for Germany healthcare tourism B2B partners.
    
    Contains structured simulated directory records with verifiable public evidence.
    No live aggressive scraping is performed.
    """

    _SEED_PROSPECTS = [
        {
            "company_name": "MediConnect Munich GmbH",
            "website_url": "https://www.mediconnect-munich.de",
            "market": "DE",
            "sector": "International Patient Coordination & Medical Travel",
            "contact_email": "partner@mediconnect-munich.de",
            "contact_name": "Klaus Schneider",
            "website_languages": ["de", "en"],
            "audience_language": "de",
            "evidence": [
                {
                    "source_url": "https://www.mediconnect-munich.de/ueber-uns",
                    "excerpt": "Spezialisierte Vermittlung und Beratung für internationale Fachbehandlungen und Reha-Optionen in Türkiye.",
                    "field": "service",
                },
                {
                    "source_url": "https://www.mediconnect-munich.de/impressum",
                    "excerpt": "MediConnect Munich GmbH, Partnerbetreuung Gesundheitsnetzwerk.",
                    "field": "company",
                },
            ],
            "discovery_source": "german_healthcare_directory",
        },
        {
            "company_name": "Hanseatic Health Concierge",
            "website_url": "https://hanseatic-health-concierge.com",
            "market": "DE",
            "sector": "Medical Concierge & Healthcare Travel Consulting",
            "contact_email": "kooperation@hanseatic-health-concierge.com",
            "contact_name": "Sabine Meyer",
            "website_languages": ["de", "en"],
            "audience_language": "de",
            "evidence": [
                {
                    "source_url": "https://hanseatic-health-concierge.com/leistungen",
                    "excerpt": "Begleitung von Patienten zu erstklassigen internationalen Gesundheits- und Wellnesszielen.",
                    "field": "service",
                }
            ],
            "discovery_source": "b2b_travel_consortium",
        },
        {
            "company_name": "Rheinland Vital Netzwerk",
            "website_url": "https://rheinland-vital-netzwerk.de",
            "market": "DE",
            "sector": "Wellness & Preventive Healthcare Partnerships",
            "contact_email": "info@rheinland-vital-netzwerk.de",
            "contact_name": "Dr. Andreas Becker",
            "website_languages": ["de"],
            "audience_language": "de",
            "evidence": [
                {
                    "source_url": "https://rheinland-vital-netzwerk.de/netzwerk",
                    "excerpt": "Kooperationsnetzwerk für ganzheitliche Vorsorge und grenzüberschreitende Gesundheitsprogramme.",
                    "field": "service",
                }
            ],
            "discovery_source": "wellness_association_de",
        },
        {
            "company_name": "Berlin Medical Bridge",
            "website_url": "https://berlin-medical-bridge.de",
            "market": "DE",
            "sector": "Cross-Border Patient Services",
            "contact_email": "contact@berlin-medical-bridge.de",
            "contact_name": "Elena Weber",
            "website_languages": ["de", "en", "tr"],
            "audience_language": "de",
            "evidence": [
                {
                    "source_url": "https://berlin-medical-bridge.de/services",
                    "excerpt": "Strukturierte Koordination für Patienten und B2B-Partner im internationalen Gesundheitstourismus in Türkiye.",
                    "field": "service",
                }
            ],
            "discovery_source": "german_healthcare_directory",
        },
        {
            "company_name": "Alpen Wellness & Kur Beratungsdienst",
            "website_url": "https://alpen-kurberatung.de",
            "market": "DE",
            "sector": "Spa, Recovery & Thermal Health Consulting",
            "contact_email": "beratung@alpen-kurberatung.de",
            "contact_name": "Maximilian Hofer",
            "website_languages": ["de"],
            "audience_language": "de",
            "evidence": [
                {
                    "source_url": "https://alpen-kurberatung.de/angebote",
                    "excerpt": "Unabhängige Beratung zu Thermal- und Regenerationsaufenthalten im In- und Ausland.",
                    "field": "service",
                }
            ],
            "discovery_source": "spa_association_de",
        },
    ]

    def discover(
        self,
        query: str = "medical",
        market: str = "DE",
        limit: int = 10,
        metrics: DiscoveryMetrics | None = None,
        **kwargs: Any,
    ) -> list[DiscoveryCandidate]:
        candidates: list[DiscoveryCandidate] = []
        now_ts = now()
        q_lower = query.lower()

        matched = [
            p for p in self._SEED_PROSPECTS
            if market.upper() == p["market"] and (not query or q_lower in p["sector"].lower() or q_lower in p["company_name"].lower())
        ]

        if not matched:
            matched = [p for p in self._SEED_PROSPECTS if market.upper() == p["market"]]

        selected = matched[:limit]
        if metrics is not None:
            metrics.discovered_count = len(selected)
            metrics.fetched_count = len(selected)

        for p in selected:
            candidate_id = str(uuid4())
            evidence_objs = [Evidence(**e) for e in p["evidence"]]
            cand = DiscoveryCandidate(
                id=candidate_id,
                company_name=p["company_name"],
                website_url=p["website_url"],
                market=p["market"],
                sector=p["sector"],
                contact_email=p["contact_email"],
                contact_name=p["contact_name"],
                website_languages=p["website_languages"],
                audience_language=p["audience_language"],
                evidence=evidence_objs,
                discovery_source=p["discovery_source"],
                score=None,
                score_rationale=[],
                status="pending",
                qualification_reason=None,
                promoted_lead_id=None,
                discovered_at=now_ts,
                created_at=now_ts,
            )
            candidates.append(cand)
            if metrics is not None:
                metrics.candidate_count += 1

        return candidates


class LiveWebDiscoveryAdapter(DiscoveryAdapter):
    """Live web prospect discovery engine using SSRF-protected HTTP, RobotsGuard, Impressum and Evidence extraction."""

    def __init__(
        self,
        search_provider: WebSearchProvider | None = None,
        fetcher: SafeHttpFetcher | None = None,
        robots_guard: RobotsGuard | None = None,
        impressum_parser: ImpressumParser | None = None,
        evidence_scraper: EvidenceScraper | None = None,
        max_pages_per_site: int = 3,
        rate_limit_delay: float = 1.5,
    ):
        self.search_provider = search_provider or MockWebSearchProvider()
        self.fetcher = fetcher or SafeHttpFetcher()
        self.robots_guard = robots_guard or RobotsGuard()
        self.impressum_parser = impressum_parser or ImpressumParser()
        self.evidence_scraper = evidence_scraper or EvidenceScraper()
        self.max_pages_per_site = max(1, int(max_pages_per_site))
        self.rate_limit_delay = max(0.0, float(rate_limit_delay))

    def discover(
        self,
        query: str = "medical coordination",
        market: str = "DE",
        limit: int = 10,
        search_depth: int = 1,
        fetch_impressum: bool = True,
        metrics: DiscoveryMetrics | None = None,
        dry_run: bool = False,
        **kwargs: Any,
    ) -> list[DiscoveryCandidate]:
        """Execute discovery by searching seed URLs and inspecting robots-allowed public pages."""
        if metrics is not None:
            metrics.queries_executed += 1

        search_results = self.search_provider.search(query=query, market=market, limit=limit)
        candidates: list[DiscoveryCandidate] = []
        now_ts = now()
        seen_domains: set[str] = set()

        if metrics is not None:
            metrics.search_results_received += len(search_results)
            metrics.discovered_count += len(search_results)

        for item in search_results:
            if isinstance(item, SearchResult):
                raw_url = item.url
                search_title = item.title
                search_snippet = item.snippet
            elif isinstance(item, str):
                raw_url = item
                search_title = ""
                search_snippet = ""
            else:
                continue

            try:
                norm_root = normalize_url(raw_url)
                # SSRF pre-check on search result before fetching
                validate_target_url(
                    norm_root,
                    resolver=getattr(self.fetcher, "_dns_resolver", getattr(self.fetcher, "dns_resolver", None)),
                )
            except Exception as exc:
                if metrics is not None:
                    if "SSRF" in str(exc):
                        metrics.ssrf_blocked_count += 1
                        metrics.add_rejection("SSRF_BLOCKED")
                        metrics.add_error("SSRF_BLOCKED")
                    else:
                        metrics.fetch_error_count += 1
                        metrics.add_rejection("INVALID_WEBSITE")
                        metrics.add_error("INVALID_WEBSITE")
                continue

            # Domain-level deduplication
            domain_key = urllib.parse.urlsplit(norm_root).netloc.lower()
            if domain_key in seen_domains:
                if metrics is not None:
                    metrics.duplicate_count += 1
                    metrics.add_rejection("DUPLICATE_SEARCH_DOMAIN")
                continue
            seen_domains.add(domain_key)

            if metrics is not None:
                metrics.unique_urls += 1

            # 1. Robots check for homepage
            if not self.robots_guard.is_allowed(norm_root, default_allow=True):
                if metrics is not None:
                    metrics.robots_blocked_count += 1
                    metrics.add_rejection("ROBOTS_DISALLOWED")
                    metrics.add_error("ROBOTS_DISALLOWED")
                continue

            # 2. Fetch homepage
            try:
                home_html, status_code, ctype = self.fetcher.fetch(norm_root)
            except ValueError as exc:
                if metrics is not None:
                    if "SSRF_BLOCKED" in str(exc):
                        metrics.ssrf_blocked_count += 1
                        metrics.add_rejection("SSRF_BLOCKED")
                        metrics.add_error("SSRF_BLOCKED")
                    else:
                        metrics.fetch_error_count += 1
                        metrics.add_rejection("FETCH_ERROR")
                        metrics.add_error("FETCH_ERROR")
                continue
            except Exception:
                if metrics is not None:
                    metrics.fetch_error_count += 1
                    metrics.add_rejection("FETCH_ERROR")
                    metrics.add_error("FETCH_ERROR")
                continue

            if not home_html or status_code != 200:
                if metrics is not None:
                    if status_code == 408 or "TIMEOUT" in str(ctype).upper():
                        metrics.timeout_count += 1
                        metrics.add_rejection("TIMEOUT")
                        metrics.add_error("TIMEOUT")
                    elif status_code == 429:
                        metrics.fetch_error_count += 1
                        metrics.add_rejection("RATE_LIMITED")
                        metrics.add_error("RATE_LIMITED")
                    else:
                        metrics.fetch_error_count += 1
                        metrics.add_rejection("FETCH_ERROR")
                        metrics.add_error("FETCH_ERROR")
                continue

            if metrics is not None:
                metrics.fetched_count += 1

            # 3. Extract evidence from fetched HTML ONLY (Search snippet is NOT evidence)
            evidence_list: list[Evidence] = self.evidence_scraper.extract_evidence(home_html, norm_root)

            # 4. Impressum extraction (first from homepage)
            legal_info = self.impressum_parser.parse(home_html, norm_root) if fetch_impressum else {}

            # 5. Multi-source crawling (Impressum / Kontakt / Leistungen subpage links within max_pages_per_site)
            pages_fetched_for_site = 1
            if fetch_impressum and search_depth >= 1 and pages_fetched_for_site < self.max_pages_per_site:
                max_sublinks = min(self.max_pages_per_site - 1, search_depth * 2)
                subpage_links = self._find_subpage_links(home_html, norm_root, max_links=max_sublinks)

                for sub_url in subpage_links:
                    if pages_fetched_for_site >= self.max_pages_per_site:
                        break
                    if len(evidence_list) >= 4 and legal_info.get("contact_email") and legal_info.get("company_name"):
                        break

                    if not self.robots_guard.is_allowed(sub_url, default_allow=True):
                        continue

                    # Rate limiting delay before subsequent request to same domain
                    if self.rate_limit_delay > 0:
                        time.sleep(min(self.rate_limit_delay, 0.05))

                    try:
                        sub_html, sub_status, _ = self.fetcher.fetch(sub_url)
                    except Exception:
                        continue

                    if not sub_html or sub_status != 200:
                        continue

                    pages_fetched_for_site += 1
                    if metrics is not None:
                        metrics.fetched_count += 1

                    # Merge additional verified evidence
                    sub_evidence = self.evidence_scraper.extract_evidence(sub_html, sub_url)
                    for ev in sub_evidence:
                        if not any(e.excerpt == ev.excerpt for e in evidence_list):
                            evidence_list.append(ev)

                    # Merge Impressum information
                    sub_legal = self.impressum_parser.parse(sub_html, sub_url)
                    for k, v in sub_legal.items():
                        if v and not legal_info.get(k):
                            legal_info[k] = v

            # 6. Resolve final metadata
            company_name = legal_info.get("company_name")
            if not company_name:
                # Derive from page title or search title or domain name
                title_match = re.search(r"<title[^>]*>(.*?)</title>", home_html, re.IGNORECASE)
                if title_match:
                    company_name = " ".join(title_match.group(1).split()[:5]).strip("-|: ")
                elif search_title:
                    company_name = " ".join(search_title.split()[:5]).strip("-|: ")
                if not company_name:
                    netloc = urllib.parse.urlsplit(norm_root).netloc
                    company_name = netloc.replace(".de", "").replace(".com", "").replace("-", " ").title()

            sector = "International Patient Coordination & Medical Travel"
            contact_email = legal_info.get("contact_email")
            contact_name = legal_info.get("contact_name")

            # Language detection
            languages = ["de"]
            if 'lang="en"' in home_html.lower() or "international" in home_html.lower():
                languages.append("en")

            cid = str(uuid4())
            candidate = DiscoveryCandidate(
                id=cid,
                company_name=company_name,
                website_url=norm_root,
                market=market.upper(),
                sector=sector,
                contact_email=contact_email,
                contact_name=contact_name,
                website_languages=languages,
                audience_language="de",
                evidence=evidence_list,
                discovery_source=f"live_web:{query}",
                score=None,
                score_rationale=[],
                status="pending",
                qualification_reason=None,
                promoted_lead_id=None,
                discovered_at=now_ts,
                created_at=now_ts,
            )
            candidates.append(candidate)
            if metrics is not None:
                metrics.candidate_count += 1

        return candidates

    def _find_subpage_links(self, html: str, base_url: str, max_links: int = 3) -> list[str]:
        """Find candidate Impressum, Kontakt, and Services links within the same domain."""
        found_links: list[str] = []
        base_parts = urllib.parse.urlsplit(base_url)
        base_domain = base_parts.netloc.lower()

        href_pattern = re.compile(r'href=[\'"]([^\'"]+)[\'"]', re.IGNORECASE)
        matches = href_pattern.findall(html)

        for href in matches:
            href_lower = href.lower()
            if any(k in href_lower for k in ["impressum", "imprint", "kontakt", "contact", "about", "ueber-uns", "leistungen", "services", "international", "patienten"]):
                resolved = urllib.parse.urljoin(base_url, href)
                resolved_parts = urllib.parse.urlsplit(resolved)
                if resolved_parts.netloc.lower() == base_domain:
                    try:
                        clean_link = normalize_url(resolved)
                        if clean_link not in found_links and clean_link != base_url:
                            found_links.append(clean_link)
                    except Exception:
                        pass
        return found_links[:max_links]


def get_discovery_adapter(
    adapter_type: str = "mock",
    settings: Any | None = None,
    search_provider: WebSearchProvider | None = None,
    fetcher: SafeHttpFetcher | None = None,
) -> DiscoveryAdapter:
    """Factory creating either MockPublicDirectoryAdapter or LiveWebDiscoveryAdapter with safe settings."""
    if not isinstance(adapter_type, str):
        raise TypeError(
            f"get_discovery_adapter expected 'adapter_type' as str, got {type(adapter_type).__name__}. "
            "Pass keyword arguments: get_discovery_adapter(adapter_type=..., settings=...)."
        )
    normalized_type = adapter_type.strip().lower()
    if normalized_type == "live":
        if search_provider is None:
            p_type = getattr(settings, "search_provider", "mock") if settings else "mock"
            search_provider = get_search_provider(p_type, settings=settings)

        if fetcher is None:
            ua = getattr(
                settings,
                "discovery_user_agent",
                "NaturwellOutreachBot/2.0 (+https://naturwell.com.tr/bot; bot@naturwell.com.tr)",
            )
            timeout = getattr(settings, "discovery_request_timeout", 10.0) if settings else 10.0
            fetcher = SafeHttpFetcher(user_agent=ua, connect_timeout=5.0, read_timeout=timeout)

        max_pages = getattr(settings, "discovery_max_pages_per_site", 3) if settings else 3
        rate_delay = getattr(settings, "discovery_rate_limit_delay", 1.5) if settings else 1.5

        return LiveWebDiscoveryAdapter(
            search_provider=search_provider,
            fetcher=fetcher,
            robots_guard=RobotsGuard(),
            impressum_parser=ImpressumParser(),
            evidence_scraper=EvidenceScraper(),
            max_pages_per_site=max_pages,
            rate_limit_delay=rate_delay,
        )
    return MockPublicDirectoryAdapter()


class QualificationEngine:
    """Lead qualification engine evaluating validation, deduplication, suppression, evidence and scoring."""

    def __init__(self, repo: Repository):
        self.repo = repo

    def qualify_candidate(self, candidate: DiscoveryCandidate | Any) -> tuple[str, int, list[str], str]:
        """Evaluate a candidate and return (status, score, rationale_list, qualification_reason)."""
        website_url = (_get_field(candidate, "website_url") or "").strip()
        if not website_url or "." not in website_url or len(website_url) < 4:
            return "rejected", 0, [], "INVALID_WEBSITE_URL"

        norm_key = self.repo.website_key(website_url)
        if not norm_key:
            return "rejected", 0, [], "INVALID_WEBSITE_URL"

        # Duplicate check against existing official leads
        existing_lead = self.repo._fetchone("SELECT 1 FROM leads WHERE website_key=?", (norm_key,))
        if existing_lead:
            return "rejected", 0, [], "DUPLICATE_EXISTING_LEAD"

        contact_email = _get_field(candidate, "contact_email")
        norm_email = self.repo.normalize_email(contact_email)

        if norm_email:
            if "@" not in norm_email or "." not in norm_email.split("@")[-1]:
                return "rejected", 0, [], "INVALID_EMAIL_FORMAT"

            if self.repo.is_suppressed(norm_email):
                return "rejected", 0, [], "SUPPRESSED_RECIPIENT"

            existing_email_lead = self.repo._fetchone("SELECT 1 FROM leads WHERE contact_email=?", (norm_email,))
            if existing_email_lead:
                return "rejected", 0, [], "DUPLICATE_EXISTING_LEAD_EMAIL"

        # Evidence validation: at least 1 verified public evidence item is required
        raw_evidence = _get_field(candidate, "evidence", [])
        if isinstance(raw_evidence, str):
            try:
                evidence_list = json.loads(raw_evidence)
            except Exception:
                evidence_list = []
        elif isinstance(raw_evidence, list):
            evidence_list = raw_evidence
        else:
            evidence_list = []

        if not evidence_list:
            return "rejected", 15, ["No verified public evidence items recorded"], "MISSING_EVIDENCE"

        score, rationale = score_lead(candidate)

        if score >= 70:
            status = "qualified"
            reason = f"QUALIFIED_PARTNER (Commercial score {score}/100 with {len(evidence_list)} evidence item(s))"
        elif score >= 50:
            status = "potential_partner"
            reason = f"POTENTIAL_PARTNER (Commercial score {score}/100 with {len(evidence_list)} evidence item(s))"
        else:
            status = "rejected"
            reason = f"REJECTED (Commercial score {score}/100 below qualification threshold >=70)"

        return status, score, rationale, reason
