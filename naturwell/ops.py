from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .config import Settings
from .logging import redact_sensitive_data
from .provider_gateway import registry
from .repository import Repository


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python -m naturwell.ops",
        description="Operational control and diagnostics CLI for Naturwell Outreach Agent.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True, help="Operational command to execute")

    # health
    subparsers.add_parser("health", help="Check service liveness and database readiness probe")

    # db-check
    subparsers.add_parser("db-check", help="Run SQLite integrity_check and foreign_key_check")

    # backup
    backup_parser = subparsers.add_parser("backup", help="Create an atomic SQLite database backup")
    backup_parser.add_argument("backup_path", nargs="?", default=None, help="Optional destination path for backup file")

    # recover-jobs
    subparsers.add_parser("recover-jobs", help="Scan and recover stale job leases and orphan runs")

    # metrics
    subparsers.add_parser("metrics", help="Aggregate and output safe operational subsystem metrics")

    # provider-check
    subparsers.add_parser("provider-check", help="Inspect external AI and search provider health and circuit states")

    args = parser.parse_args()

    settings = Settings.from_environment()
    repo = Repository(settings.database_path)

    if args.command == "health":
        ready, reason = repo.is_ready()
        res: dict[str, Any] = {
            "service": "naturwell-outreach-agent",
            "version": "2.0.0",
            "liveness": "alive",
            "readiness": "ready" if ready else "not_ready",
            "readiness_reason": reason,
            "database_path": settings.database_path,
            "test_mode": settings.test_mode,
            "require_human_approval": settings.require_human_approval,
        }
        print(json.dumps(res, indent=2))
        sys.exit(0 if ready else 1)

    elif args.command == "db-check":
        integrity = repo.check_integrity()
        print(json.dumps(integrity, indent=2))
        sys.exit(0 if integrity.get("status") == "ok" else 1)

    elif args.command == "backup":
        try:
            backup_path = repo.create_backup(args.backup_path)
            res = {
                "status": "success",
                "backup_path": backup_path,
            }
            print(json.dumps(res, indent=2))
            sys.exit(0)
        except Exception as e:
            print(json.dumps({"status": "error", "message": str(e)}, indent=2), file=sys.stderr)
            sys.exit(1)

    elif args.command == "recover-jobs":
        try:
            recovery_result = repo.recover_expired_job_leases()
            print(json.dumps(recovery_result, indent=2))
            sys.exit(0)
        except Exception as e:
            print(json.dumps({"status": "error", "message": str(e)}, indent=2), file=sys.stderr)
            sys.exit(1)

    elif args.command == "metrics":
        metrics = repo.get_metrics_summary()
        safe_metrics = redact_sensitive_data(metrics)
        print(json.dumps(safe_metrics, indent=2))
        sys.exit(0)

    elif args.command == "provider-check":
        # Register providers to populate registry
        from .ai_providers import register_standard_ai_providers
        from .discovery import register_standard_search_providers

        register_standard_ai_providers(settings)
        register_standard_search_providers(settings)

        health_summary = [h.to_dict() for h in registry.get_health_summary(settings)]
        report = {
            "external_provider_mode": settings.external_provider_mode,
            "ai_provider_enabled": settings.ai_provider_enabled,
            "search_provider_enabled": settings.search_provider_enabled,
            "providers": health_summary,
        }
        print(json.dumps(report, indent=2))
        sys.exit(0)

    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
