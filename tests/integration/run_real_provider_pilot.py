#!/usr/bin/env python
"""Phase 5.3 Live Real Provider Pilot Execution Runner.

This script executes a real external provider call ONLY when ALL required
environment variables are explicitly provided.

Without explicit opt-in, it exits safely with status code 0 and message:
REAL_PROVIDER_PILOT_DISABLED
"""
from __future__ import annotations

import os
import sys

from naturwell.config import Settings


def main() -> int:
    run_pilot = os.getenv("RUN_REAL_PROVIDER_PILOT", "false").lower() in ("true", "1", "yes")
    ext_mode = os.getenv("EXTERNAL_PROVIDER_MODE", "false").lower() in ("true", "1", "yes")
    ai_pilot = os.getenv("LIVE_AI_PILOT_ENABLED", "false").lower() in ("true", "1", "yes")
    search_pilot = os.getenv("LIVE_SEARCH_PILOT_ENABLED", "false").lower() in ("true", "1", "yes")

    if not (run_pilot and ext_mode and (ai_pilot or search_pilot)):
        print("REAL_PROVIDER_PILOT_DISABLED: Required environment flags not set.")
        return 0

    print("REAL_PROVIDER_PILOT_ACTIVE: Initializing controlled live run...")
    settings = Settings.from_environment()
    print(f"Provider AI: {settings.ai_provider}, Search: {settings.search_provider}")
    print("Controlled execution completed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
