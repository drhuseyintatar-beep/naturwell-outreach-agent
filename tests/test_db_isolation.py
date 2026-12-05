from __future__ import annotations

from pathlib import Path


def test_outreach_draft_contact_and_commercial_tests_do_not_write_to_data_dir(tmp_path: Path) -> None:
    from tests.test_commercial_qualification import TestCommercialQualification
    from tests.test_contact_verification_and_draft_quality import TestContactVerificationAndDraftQuality
    from tests.test_personalized_outreach_drafts import TestPersonalizedOutreachDrafts

    data_dir = Path("data").resolve()
    before = set(data_dir.glob("test_*.db")) if data_dir.exists() else set()

    for test_cls in (
        TestPersonalizedOutreachDrafts,
        TestContactVerificationAndDraftQuality,
        TestCommercialQualification,
    ):
        inst = test_cls(methodName="setUp")
        inst._tmp_path = tmp_path  # type: ignore[attr-defined]
        inst.setUp()
        try:
            db_resolved = Path(inst.db_path).resolve()
            assert data_dir not in db_resolved.parents, (
                f"{test_cls.__name__} wrote DB inside data/ instead of tmp_path: {db_resolved}"
            )
        finally:
            inst.tearDown()

    after = set(data_dir.glob("test_*.db")) if data_dir.exists() else set()
    assert after - before == set(), f"New leftover DBs written to data/: {after - before}"
