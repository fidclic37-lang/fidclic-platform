"""
One join-link slug, one business (user, 2026-11-30 — load lab: 50 shops named
« Pizzeria Roma » made at the same moment got 37 slugs for 50 shops, so two
shops shared /join/<slug> and a customer could sign up at the wrong one).

db.slug_claims {_id: slug, tenant_id, at}: the _id is unique, so of two
requests that pick the same free slug at the same moment only one insert
succeeds — the other moves to the next number. Every place that gives a
business a slug claims it first: server._unique_slug (sign-up step 1 and 2,
Google / Apple, the super admin's « Ajouter un commerce ») and the owner's
rename (features/join_link.put_slug). Slugs of businesses made before this
have no claim; they are still read from tenants.slug / previous_slugs.
"""
from datetime import datetime, timezone
from typing import Any, Iterable

from pymongo.errors import DuplicateKeyError


def claim(db: Any, slug: str, tenant_id: str) -> bool:
    """True when `slug` is now this business's (or already was)."""
    if not slug or not tenant_id:
        return False
    try:
        db.slug_claims.insert_one({"_id": slug, "tenant_id": tenant_id, "at": datetime.now(timezone.utc)})
        return True
    except DuplicateKeyError:
        got = db.slug_claims.find_one({"_id": slug}, {"tenant_id": 1}) or {}
        return got.get("tenant_id") == tenant_id


def owner(db: Any, slug: str):
    """The business that claimed `slug`, or None."""
    return (db.slug_claims.find_one({"_id": slug}, {"tenant_id": 1}) or {}).get("tenant_id")


def release(db: Any, tenant_ids: Iterable[str]) -> int:
    """Free the slugs of businesses that are gone (purged sign-up drafts, a
    create that failed after its slug was claimed)."""
    ids = [t for t in tenant_ids if t]
    if not ids:
        return 0
    return int(getattr(db.slug_claims.delete_many({"tenant_id": {"$in": ids}}), "deleted_count", 0) or 0)
