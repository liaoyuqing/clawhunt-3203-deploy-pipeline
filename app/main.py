"""Read-only API used as the deployment target for the delivery gate demo."""
from __future__ import annotations

import json

import redis
from fastapi import FastAPI, HTTPException
from sqlalchemy import select

from app.config import load
from app.db import SessionLocal, ping
from app.models import KnowledgeArticle, Member, Opportunity, Resource, Space

settings = load()
app = FastAPI(title="delivery-gate demo api", version=settings.image_tag)
_redis = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=3, socket_timeout=3)


@app.get("/healthz")
def healthz() -> dict:
    if settings.fault == "healthz_fail":
        raise HTTPException(status_code=503, detail="liveness probe failed (fault injection)")
    return {"status": "ok", "tag": settings.image_tag, "node": settings.node_name}


@app.get("/readyz")
def readyz() -> dict:
    if settings.fault == "readyz_fail":
        raise HTTPException(status_code=503, detail="readiness probe failed (fault injection)")
    try:
        ping()
    except Exception:
        raise HTTPException(status_code=503, detail="database not ready")
    try:
        _redis.ping()
    except Exception:
        raise HTTPException(status_code=503, detail="redis not ready")
    return {"status": "ready", "database": "ok", "redis": "ok", "tag": settings.image_tag}


@app.get("/api/v1/meta")
def meta() -> dict:
    return {"tag": settings.image_tag, "node": settings.node_name, "schema": settings.db_schema}


def _rows(model, limit: int = 5) -> list[dict]:
    with SessionLocal() as session:
        rows = session.scalars(select(model).where(model.deleted_at.is_(None)).limit(limit)).all()
        out = []
        for row in rows:
            item = {c.name: getattr(row, c.name) for c in row.__table__.columns}
            out.append({k: (str(v) if k in {"id", "org_id", "site_id", "created_by"} else (v.isoformat() if hasattr(v, "isoformat") else v)) for k, v in item.items()})
        return out


@app.get("/api/v1/members")
def members() -> dict:
    return {"items": _rows(Member), "tag": settings.image_tag}


@app.get("/api/v1/spaces")
def spaces() -> dict:
    return {"items": _rows(Space), "tag": settings.image_tag}


@app.get("/api/v1/resources")
def resources() -> dict:
    return {"items": _rows(Resource), "tag": settings.image_tag}


@app.get("/api/v1/opportunities")
def opportunities() -> dict:
    return {"items": _rows(Opportunity), "tag": settings.image_tag}


@app.get("/api/v1/knowledge")
def knowledge() -> dict:
    return {"items": _rows(KnowledgeArticle), "tag": settings.image_tag}
