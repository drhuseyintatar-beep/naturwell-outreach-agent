"""Discovery candidates: create, filter, qualify, reject, promote.

Mixin of naturwell.repository.Repository; relies on its connection helpers
(_write, _fetchone, _fetchall, _connection, audit).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any
from uuid import uuid4

from ..models import DiscoveryCandidate, Evidence, LeadInput
from .common import now


class DiscoveryMixin:

    # --- Discovery Candidates ---
    def add_candidate(self, candidate: DiscoveryCandidate, run_id: str | None = None) -> str:
        norm_key = self.website_key(candidate.website_url)
        if not norm_key:
            raise ValueError("INVALID_WEBSITE_URL")

        cid = candidate.id or str(uuid4())
        normalized_email = self.normalize_email(candidate.contact_email)
        now_ts = now()
        disc_run_id = run_id or candidate.discovery_run_id
        created_ts = candidate.created_at or now_ts
        updated_ts = candidate.updated_at or created_ts

        try:
            self._write(
                """
                INSERT INTO discovery_candidates (
                    id, company_name, website_url, website_key, market, sector,
                    contact_email, contact_name, website_languages, audience_language,
                    evidence, discovery_source, discovery_run_id, score, score_rationale,
                    status, qualification_reason, promoted_lead_id, discovered_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    candidate.company_name.strip(),
                    candidate.website_url.strip(),
                    norm_key,
                    candidate.market.strip().upper(),
                    candidate.sector.strip(),
                    normalized_email,
                    candidate.contact_name.strip() if candidate.contact_name else None,
                    json.dumps(candidate.website_languages),
                    candidate.audience_language.strip().lower() if candidate.audience_language else None,
                    json.dumps([e.__dict__ for e in candidate.evidence]),
                    candidate.discovery_source,
                    disc_run_id,
                    candidate.score,
                    json.dumps(candidate.score_rationale) if candidate.score_rationale else None,
                    candidate.status,
                    candidate.qualification_reason,
                    candidate.promoted_lead_id,
                    candidate.discovered_at or now_ts,
                    created_ts,
                    updated_ts,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("DUPLICATE_CANDIDATE") from exc

        self.audit(
            "candidate_discovered",
            "candidate",
            cid,
            actor="discovery",
            company_name=candidate.company_name,
            source=candidate.discovery_source,
            discovery_run_id=disc_run_id,
        )
        return cid

    def get_candidate(self, candidate_id: str) -> sqlite3.Row:
        row = self._fetchone("SELECT * FROM discovery_candidates WHERE id=?", (candidate_id,))
        if not row:
            raise KeyError("CANDIDATE_NOT_FOUND")
        return row

    def list_candidates(
        self,
        status: str | None = None,
        qualification_status: str | None = None,
        market: str | None = None,
        discovery_source: str | None = None,
        minimum_score: int | None = None,
        maximum_score: int | None = None,
        has_email: bool | None = None,
        has_evidence: bool | None = None,
        website: str | None = None,
        email: str | None = None,
        run_id: str | None = None,
        discovery_run_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
        sort_by: str = "score",
        sort_direction: str = "desc",
    ) -> list[sqlite3.Row]:
        # Strict sorting whitelist check
        allowed_sort_fields = {"created_at", "updated_at", "score", "status", "company_name", "discovered_at"}
        if sort_by not in allowed_sort_fields:
            raise ValueError(f"INVALID_SORT_FIELD: {sort_by}")

        direction = sort_direction.lower()
        if direction not in ("asc", "desc"):
            raise ValueError(f"INVALID_SORT_DIRECTION: {sort_direction}")

        bounded_limit = min(max(1, limit), 100)

        conditions: list[str] = []
        params: list[Any] = []

        effective_status = status or qualification_status
        if effective_status:
            conditions.append("status = ?")
            params.append(effective_status.strip().lower())

        if market:
            conditions.append("market = ?")
            params.append(market.strip().upper())

        if discovery_source:
            conditions.append("discovery_source = ?")
            params.append(discovery_source.strip())

        if minimum_score is not None:
            conditions.append("score >= ?")
            params.append(int(minimum_score))

        if maximum_score is not None:
            conditions.append("score <= ?")
            params.append(int(maximum_score))

        if has_email is True:
            conditions.append("contact_email IS NOT NULL AND contact_email != ''")
        elif has_email is False:
            conditions.append("(contact_email IS NULL OR contact_email = '')")

        if has_evidence is True:
            conditions.append("evidence IS NOT NULL AND evidence != '[]' AND evidence != ''")
        elif has_evidence is False:
            conditions.append("(evidence IS NULL OR evidence = '[]' OR evidence = '')")

        if website:
            conditions.append("(website_url LIKE ? OR website_key LIKE ?)")
            w_pat = f"%{website.strip()}%"
            params.extend([w_pat, w_pat])

        if email:
            conditions.append("contact_email LIKE ?")
            params.append(f"%{email.strip().lower()}%")

        effective_run_id = run_id or discovery_run_id
        if effective_run_id:
            conditions.append("discovery_run_id = ?")
            params.append(effective_run_id.strip())

        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        
        if sort_by == "score":
            order_clause = f"ORDER BY (score IS NULL), score {direction.upper()}, created_at DESC"
        else:
            order_clause = f"ORDER BY {sort_by} {direction.upper()}"

        query = f"SELECT * FROM discovery_candidates {where_clause} {order_clause} LIMIT ? OFFSET ?"
        params.extend([bounded_limit, offset])

        return self._fetchall(query, tuple(params))

    def summarize_candidates(self) -> dict[str, Any]:
        """Aggregate workspace candidate counts, queues, and score distribution."""
        row = self._fetchone(
            """
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) as pending,
                SUM(CASE WHEN status = 'qualified' THEN 1 ELSE 0 END) as qualified,
                SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END) as rejected,
                SUM(CASE WHEN status = 'promoted' THEN 1 ELSE 0 END) as promoted,
                SUM(CASE WHEN contact_email IS NOT NULL AND contact_email != '' THEN 1 ELSE 0 END) as has_email_count,
                SUM(CASE WHEN evidence IS NOT NULL AND evidence != '[]' AND evidence != '' THEN 1 ELSE 0 END) as has_evidence_count,
                SUM(CASE WHEN score >= 0 AND score < 50 THEN 1 ELSE 0 END) as score_0_49,
                SUM(CASE WHEN score >= 50 AND score < 70 THEN 1 ELSE 0 END) as score_50_69,
                SUM(CASE WHEN score >= 70 AND score < 85 THEN 1 ELSE 0 END) as score_70_84,
                SUM(CASE WHEN score >= 85 THEN 1 ELSE 0 END) as score_85_100
            FROM discovery_candidates
            """
        )
        if not row:
            return {
                "total": 0, "pending": 0, "qualified": 0, "rejected": 0, "promoted": 0,
                "ready_for_review": 0, "has_contact_email_count": 0, "has_evidence_count": 0,
                "score_distribution": {"0_49": 0, "50_69": 0, "70_84": 0, "85_100": 0},
                "queue_distribution": {"READY_FOR_REVIEW": 0, "QUALIFIED": 0, "REJECTED": 0, "PENDING": 0, "PROMOTED": 0},
            }

        tot = row["total"] or 0
        pend = row["pending"] or 0
        qual = row["qualified"] or 0
        rej = row["rejected"] or 0
        prom = row["promoted"] or 0
        ready_review = pend + qual

        return {
            "total": tot,
            "pending": pend,
            "qualified": qual,
            "rejected": rej,
            "promoted": prom,
            "ready_for_review": ready_review,
            "has_contact_email_count": row["has_email_count"] or 0,
            "has_evidence_count": row["has_evidence_count"] or 0,
            "score_distribution": {
                "0_49": row["score_0_49"] or 0,
                "50_69": row["score_50_69"] or 0,
                "70_84": row["score_70_84"] or 0,
                "85_100": row["score_85_100"] or 0,
            },
            "queue_distribution": {
                "READY_FOR_REVIEW": ready_review,
                "QUALIFIED": qual,
                "REJECTED": rej,
                "PENDING": pend,
                "PROMOTED": prom,
            },
        }

    def update_candidate_qualification(
        self,
        candidate_id: str,
        status: str,
        score: int,
        rationale: list[str],
        reason: str,
    ) -> None:
        self.get_candidate(candidate_id)
        now_ts = now()
        self._write(
            "UPDATE discovery_candidates SET status=?, score=?, score_rationale=?, qualification_reason=?, updated_at=? WHERE id=?",
            (status, score, json.dumps(rationale), reason, now_ts, candidate_id),
        )
        self.audit(
            "candidate_qualified",
            "candidate",
            candidate_id,
            actor="system",
            status=status,
            score=score,
            reason=reason,
        )

    def reject_candidate(self, candidate_id: str, actor: str = "operator", reason: str = "NOT_RELEVANT") -> None:
        """Reject a candidate manually by operator with idempotency check."""
        cand = self.get_candidate(candidate_id)
        if cand["status"] == "promoted":
            raise ValueError("CANNOT_REJECT_PROMOTED_CANDIDATE")
        clean_reason = reason.strip() if reason else "NOT_RELEVANT"
        if cand["status"] == "rejected" and cand["qualification_reason"] == clean_reason:
            # Idempotent re-rejection with same reason
            return
        now_ts = now()
        self._write(
            "UPDATE discovery_candidates SET status='rejected', qualification_reason=?, updated_at=? WHERE id=?",
            (clean_reason, now_ts, candidate_id),
        )
        self.audit("candidate_rejected", "candidate", candidate_id, actor=actor, reason=clean_reason)

    def promote_candidate_to_lead(self, candidate_id: str, actor: str = "operator") -> str:
        """Promote a qualified candidate into an official Lead in the leads table."""
        candidate = self.get_candidate(candidate_id)
        if candidate["status"] == "promoted":
            return candidate["promoted_lead_id"]

        if candidate["status"] != "qualified":
            raise ValueError("ONLY_QUALIFIED_CANDIDATES_CAN_BE_PROMOTED")

        raw_evidence = json.loads(candidate["evidence"]) if candidate["evidence"] else []
        evidence_objs = [Evidence(**e) for e in raw_evidence]
        raw_langs = json.loads(candidate["website_languages"]) if candidate["website_languages"] else []

        lead_input = LeadInput(
            company_name=candidate["company_name"],
            website_url=candidate["website_url"],
            market=candidate["market"],
            sector=candidate["sector"],
            contact_email=candidate["contact_email"],
            contact_name=candidate["contact_name"],
            website_languages=raw_langs,
            audience_language=candidate["audience_language"],
            evidence=evidence_objs,
        )

        now_ts = now()
        try:
            lead_id = self.add_lead(lead_input)
        except ValueError as exc:
            # If lead already exists, link and mark promoted
            if "DUPLICATE_LEAD" in str(exc):
                existing_row = self._fetchone("SELECT id FROM leads WHERE website_key=?", (self.website_key(candidate["website_url"]),))
                if existing_row:
                    lead_id = existing_row["id"]
                    self._write(
                        "UPDATE discovery_candidates SET status='promoted', promoted_lead_id=?, updated_at=? WHERE id=?",
                        (lead_id, now_ts, candidate_id),
                    )
                    return lead_id
            raise

        if candidate["score"] is not None:
            rationale = json.loads(candidate["score_rationale"]) if candidate["score_rationale"] else []
            self.update_lead_score(lead_id, candidate["score"], rationale)

        self._write(
            "UPDATE discovery_candidates SET status='promoted', promoted_lead_id=?, updated_at=? WHERE id=?",
            (lead_id, now_ts, candidate_id),
        )
        self.audit("candidate_promoted", "candidate", candidate_id, actor=actor, lead_id=lead_id)
        return lead_id

    def bulk_promote_candidates(
        self,
        actor: str = "operator",
        limit: int = 100,
        candidate_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Batch promote qualified candidates safely with bounded limit."""
        max_limit = min(max(1, limit), 100)

        if candidate_ids is not None:
            target_ids = candidate_ids[:max_limit]
            placeholders = ",".join(["?"] * len(target_ids))
            rows = self._fetchall(f"SELECT * FROM discovery_candidates WHERE id IN ({placeholders})", tuple(target_ids)) if target_ids else []
        else:
            rows = self.list_candidates(status="qualified", limit=max_limit)

        promoted: list[dict[str, str]] = []
        promoted_ids: list[str] = []
        skipped_ids: list[str] = []
        reasons: dict[str, int] = {}
        skipped_count = 0
        rejected_count = 0
        failed_count = 0

        for r in rows:
            cid = r["id"]
            if r["status"] != "qualified":
                skipped_count += 1
                skipped_ids.append(cid)
                if r["status"] == "rejected":
                    rejected_count += 1
                reason_key = "ALREADY_PROMOTED" if r["status"] == "promoted" else f"SKIPPED_{r['status'].upper()}"
                reasons[reason_key] = reasons.get(reason_key, 0) + 1
                continue

            try:
                lead_id = self.promote_candidate_to_lead(cid, actor=actor)
                promoted.append({"candidate_id": cid, "lead_id": lead_id})
                promoted_ids.append(cid)
            except ValueError as exc:
                failed_count += 1
                skipped_ids.append(cid)
                err_str = str(exc)
                reasons[err_str] = reasons.get(err_str, 0) + 1
            except Exception as exc:
                failed_count += 1
                skipped_ids.append(cid)
                err_name = type(exc).__name__
                reasons[err_name] = reasons.get(err_name, 0) + 1

        return {
            "requested": len(rows),
            "promoted": len(promoted),
            "skipped": skipped_count,
            "rejected": rejected_count,
            "failed": failed_count,
            "errors": failed_count,
            "promoted_leads": promoted,
            "promoted_candidate_ids": promoted_ids,
            "skipped_candidate_ids": skipped_ids,
            "reasons": reasons,
            "promoted_count": len(promoted),  # backward compatibility
        }

    def promote_all_qualified(self, actor: str = "operator") -> list[dict[str, str]]:
        """Batch promote all currently qualified candidates returning list of promoted items."""
        res = self.bulk_promote_candidates(actor=actor, limit=100)
        return res["promoted_leads"]

    def get_run_candidates(
        self,
        run_id: str,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[dict[str, int], list[sqlite3.Row]]:
        """Retrieve candidates for a specific run along with summary counts."""
        self.get_discovery_run(run_id)  # verifies existence or raises KeyError
        bounded_limit = min(max(1, limit), 100)

        counts_row = self._fetchone(
            """
            SELECT 
                COUNT(*) as total,
                SUM(CASE WHEN status='qualified' THEN 1 ELSE 0 END) as qualified,
                SUM(CASE WHEN status='rejected' THEN 1 ELSE 0 END) as rejected,
                SUM(CASE WHEN status='promoted' THEN 1 ELSE 0 END) as promoted,
                SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) as pending
            FROM discovery_candidates
            WHERE discovery_run_id=?
            """,
            (run_id,),
        )

        candidate_counts = {
            "total": counts_row["total"] if counts_row and counts_row["total"] is not None else 0,
            "qualified": counts_row["qualified"] if counts_row and counts_row["qualified"] is not None else 0,
            "rejected": counts_row["rejected"] if counts_row and counts_row["rejected"] is not None else 0,
            "promoted": counts_row["promoted"] if counts_row and counts_row["promoted"] is not None else 0,
            "pending": counts_row["pending"] if counts_row and counts_row["pending"] is not None else 0,
        }

        rows = self._fetchall(
            "SELECT * FROM discovery_candidates WHERE discovery_run_id=? ORDER BY created_at DESC LIMIT ? OFFSET ?",
            (run_id, bounded_limit, offset),
        )
        return candidate_counts, rows
