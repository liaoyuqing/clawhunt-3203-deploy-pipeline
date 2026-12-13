"""Deterministic, fully fictional demo rows for the read-only endpoints."""
from __future__ import annotations

import uuid

from sqlalchemy import delete

from app.db import SessionLocal
from app.models import KnowledgeArticle, Member, Opportunity, Resource, Space

ORG = uuid.UUID("00000000-0000-4000-8000-000000000001")
SITE = uuid.UUID("00000000-0000-4000-8000-000000000002")
ACTOR = uuid.UUID("00000000-0000-4000-8000-000000000003")


def _id(n: int) -> uuid.UUID:
    return uuid.UUID(f"00000000-0000-4000-8000-{n:012d}")


def main() -> None:
    with SessionLocal() as session:
        for model in (Member, Space, Resource, Opportunity, KnowledgeArticle):
            session.execute(delete(model).where(model.org_id == ORG))
        session.add_all(
            [
                Member(id=_id(10 + i), org_id=ORG, site_id=SITE, created_by=ACTOR, display_name=f"member-alpha-{i}", email=f"alpha{i}@example.test", tier="gold", status="active")
                for i in range(1, 4)
            ]
        )
        session.add_all([Space(id=_id(21), org_id=ORG, site_id=SITE, created_by=ACTOR, name="space-north", capacity=24)])
        session.add_all([Resource(id=_id(31), org_id=ORG, site_id=SITE, created_by=ACTOR, title="resource-listing", kind="venue")])
        session.add_all([Opportunity(id=_id(41), org_id=ORG, site_id=SITE, created_by=ACTOR, title="opportunity-brief", stage="qualified")])
        session.add_all([KnowledgeArticle(id=_id(51), org_id=ORG, site_id=SITE, created_by=ACTOR, title="sop-onboarding", body="fictional onboarding steps")])
        session.commit()
        print("seed ok")


if __name__ == "__main__":
    main()
