from __future__ import annotations

import unittest
import httpx

from naturwell.scraper import SafeHttpFetcher


def _public_dns_resolver(host: str) -> list[str]:
    if host in {"public-site.de", "public-a.de", "public-b.de", "loop.de"}:
        return ["194.25.0.1"]
    return ["127.0.0.1"]


class SsrfRedirectProtectionTests(unittest.TestCase):
    def test_01_redirect_302_to_loopback_127_0_0_1_blocked_without_connecting(self) -> None:
        visited_urls: list[str] = []

        def mock_transport(url: str, headers: dict[str, str], timeout: float):
            visited_urls.append(url)
            if url == "https://public-site.de/start":
                return (
                    b"",
                    302,
                    "text/html",
                    {"Location": "http://127.0.0.1:8000/ops/db-check"},
                )
            return b"SHOULD NEVER BE FETCHED", 200, "text/html", {}

        fetcher = SafeHttpFetcher(dns_resolver=_public_dns_resolver, transport=mock_transport)
        with self.assertRaises(ValueError) as ctx:
            fetcher.fetch("https://public-site.de/start")

        self.assertIn("SSRF_BLOCKED", str(ctx.exception))
        self.assertEqual(visited_urls, ["https://public-site.de/start"])

    def test_02_redirect_301_and_307_to_cloud_metadata_and_private_ip_blocked(self) -> None:
        for code, target in (
            (301, "http://169.254.169.254/latest/meta-data/"),
            (307, "http://10.0.0.5/secret"),
            (308, "http://localhost/admin"),
        ):
            visited_urls: list[str] = []

            def make_transport(status_code: int, location: str):
                def _tr(url: str, headers: dict[str, str], timeout: float):
                    visited_urls.append(url)
                    if url == "https://public-site.de/entry":
                        return b"", status_code, "text/html", {"Location": location}
                    return b"INTERNAL SECRET", 200, "text/html", {}

                return _tr

            fetcher = SafeHttpFetcher(
                dns_resolver=_public_dns_resolver,
                transport=make_transport(code, target),
            )
            with self.assertRaises(ValueError, msg=f"Should block {code} -> {target}") as ctx:
                fetcher.fetch("https://public-site.de/entry")
            self.assertIn("SSRF_BLOCKED", str(ctx.exception))
            self.assertEqual(visited_urls, ["https://public-site.de/entry"])

    def test_03_excessive_redirects_exceeding_max_redirects_rejected(self) -> None:
        visited_urls: list[str] = []

        def loop_transport(url: str, headers: dict[str, str], timeout: float):
            visited_urls.append(url)
            hop = len(visited_urls)
            return b"", 302, "text/html", {"Location": f"https://loop.de/step-{hop}"}

        fetcher = SafeHttpFetcher(
            dns_resolver=_public_dns_resolver,
            transport=loop_transport,
            max_redirects=5,
        )
        with self.assertRaises(ValueError) as ctx:
            fetcher.fetch("https://loop.de/step-0")

        self.assertIn("TOO_MANY_REDIRECTS", str(ctx.exception))
        # Initial request + 5 redirects followed = 6 requests, rejected before 6th redirect hop
        self.assertEqual(len(visited_urls), 6)

    def test_04_valid_single_hop_public_redirect_and_relative_location_succeeds(self) -> None:
        visited_urls: list[str] = []

        def ok_redirect_transport(url: str, headers: dict[str, str], timeout: float):
            visited_urls.append(url)
            if url == "https://public-a.de/old":
                return b"", 302, "text/html", {"Location": "https://public-b.de/inter"}
            if url == "https://public-b.de/inter":
                return b"", 302, "text/html", {"Location": "/final"}
            if url == "https://public-b.de/final":
                return b"<html><body><h1>Verified Partner</h1></body></html>", 200, "text/html; charset=utf-8", {}
            return b"Unexpected", 404, "text/plain", {}

        fetcher = SafeHttpFetcher(dns_resolver=_public_dns_resolver, transport=ok_redirect_transport)
        html, status_code, ctype = fetcher.fetch("https://public-a.de/old")

        self.assertEqual(status_code, 200)
        self.assertEqual(ctype, "text/html")
        self.assertIsNotNone(html)
        self.assertIn("Verified Partner", html or "")
        self.assertEqual(
            visited_urls,
            [
                "https://public-a.de/old",
                "https://public-b.de/inter",
                "https://public-b.de/final",
            ],
        )

    def test_05_httpx_live_client_uses_follow_redirects_false_and_blocks_ssrf(self) -> None:
        called_urls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            called_urls.append(str(request.url))
            if str(request.url) == "https://public-site.de/redirect-to-internal":
                return httpx.Response(
                    status_code=302,
                    headers={"Location": "http://127.0.0.1:8000/ops/db-check"},
                )
            return httpx.Response(status_code=200, text="SHOULD NOT REACH")

        mock_httpx_transport = httpx.MockTransport(handler)
        fetcher = SafeHttpFetcher(
            dns_resolver=_public_dns_resolver,
            httpx_transport=mock_httpx_transport,
        )
        with self.assertRaises(ValueError) as ctx:
            fetcher.fetch("https://public-site.de/redirect-to-internal")

        self.assertIn("SSRF_BLOCKED", str(ctx.exception))
        self.assertEqual(called_urls, ["https://public-site.de/redirect-to-internal"])


if __name__ == "__main__":
    unittest.main()
