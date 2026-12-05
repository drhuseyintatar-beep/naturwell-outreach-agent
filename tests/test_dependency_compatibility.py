from __future__ import annotations

import pathlib
import unittest

from fastapi.testclient import TestClient
from packaging.requirements import Requirement
from packaging.version import Version

from naturwell.api import app


class DependencyCompatibilityTests(unittest.TestCase):
    def test_01_requirements_pins_opentelemetry_below_breaking_1_46(self) -> None:
        req_path = pathlib.Path(__file__).resolve().parent.parent / "requirements.txt"
        lines = [
            line.strip()
            for line in req_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        reqs = {Requirement(line).name.lower(): Requirement(line) for line in lines}

        for pkg in ("opentelemetry-api", "opentelemetry-sdk"):
            self.assertIn(pkg, reqs, f"{pkg} must be explicitly pinned in requirements.txt")
            spec = reqs[pkg].specifier
            self.assertIn(Version("1.45.3"), spec, f"{pkg} specifier '{spec}' should allow 1.45.3")
            self.assertNotIn(Version("1.46.0"), spec, f"{pkg} specifier '{spec}' must reject 1.46.0")

    def test_02_fastapi_asgi_telemetry_health_returns_200_without_type_error(self) -> None:
        client = TestClient(app, raise_server_exceptions=True)
        res = client.get("/health")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json().get("status"), "healthy")


if __name__ == "__main__":
    unittest.main()
