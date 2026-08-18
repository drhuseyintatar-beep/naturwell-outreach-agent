from __future__ import annotations

import os
import unittest

from naturwell.config import Settings


class LiveProviderIntegrationTests(unittest.TestCase):
    """
    Optional live integration tests against real external providers.
    STRICTLY SKIPPED by default.
    Only executed when RUN_LIVE_PROVIDER_TESTS=true and EXTERNAL_PROVIDER_MODE=true.
    """

    def setUp(self):
        self.settings = Settings.from_environment()
        if not (self.settings.run_live_provider_tests and self.settings.external_provider_mode):
            self.skipTest(
                "Live provider tests skipped because RUN_LIVE_PROVIDER_TESTS and EXTERNAL_PROVIDER_MODE are not both true."
            )

    def test_live_ai_provider_smoke(self):
        if not self.settings.ai_provider_enabled or not self.settings.ai_api_key:
            self.skipTest("Live AI provider not enabled or API key missing.")
        from naturwell.ai_providers import OpenAICompatibleAIProvider
        provider = OpenAICompatibleAIProvider(
            api_key=self.settings.ai_api_key,
            model=self.settings.ai_model,
        )
        health = provider.health()
        self.assertTrue(health.configured)

    def test_live_search_provider_smoke(self):
        if not self.settings.search_provider_enabled or not self.settings.search_api_key:
            self.skipTest("Live Search provider not enabled or API key missing.")
        from naturwell.discovery import LiveWebSearchProvider
        provider = LiveWebSearchProvider(api_key=self.settings.search_api_key)
        health = provider.health()
        self.assertTrue(health.configured)


if __name__ == "__main__":
    unittest.main()
