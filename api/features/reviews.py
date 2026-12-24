"""
Reviews & Ratings — additive feature module.

Status: ✅ Implemented.
Mounts at: /api/owner/reviews/* (customers write via /api/public/reviews)
Collection: `reviews`

A customer leaves a 1–5 star review with optional text after a visit.
Owner sees a list, sees aggregated stats, and can post a public response.

Plumbing for the AI Complaint-Deflection feature lives in
`ai_brand_voice.py` and consumes events from this collection.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from auth import require_role
from models import TokenData

# A review at or below this asks for a reply. Out of ten, so the bottom half.
NEEDS_RESPONSE_AT = 5

router = APIRouter(tags=["reviews"])
_db = None


def init(db):
    global _db
    _db = db
    try:
        db.reviews.create_index([("tenant_id", 1), ("created_at", -1)])
        db.reviews.create_index("customer_id")
    except Exception:
        pass


class OwnerResponse(BaseModel):
    response_text: str


# NOTE — POST /api/customer/reviews and GET /api/customer/reviews/{slug} are
# gone (security audit 2026-12-21, user 2026-12-23 « dono band karo »). No page
# used them: the writer took a card NUMBER alone (printed in its QR, so anyone
# could review in a client's name) and the list gave every shop's reviews, with
# first names, to anyone — private feedback included. Reviews are written by
# POST /api/public/reviews (server.py), from the card's own phone only.


# NOTE — GET /api/owner/reviews is NOT defined here.
#
# It used to be, and it was dead code: server.py declares the same path with
# its own decorator, and `register_all` runs at the very bottom of server.py,
# so server.py's handler was always registered first and FastAPI always served
# that one. This one never ran.
#
# Removing it is not cosmetic. The two answered differently — server.py's
# takes branch_id / sentiment / topic / min_rating / max_rating / limit and
# attaches customer_name and customer_tier, which is exactly what the reviews
# drill-down reads; this one took only rating / days and returned bare rows.
# Had the registration order ever shifted, the page would have silently lost
# every customer name and every filter.
#
# The routes below are this module's own and are not duplicated anywhere.


@router.get("/api/owner/reviews/stats")
def review_stats(
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
    days: int = 30,
):
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows = list(_db.reviews.find({"tenant_id": token_data.tenant_id, "created_at": {"$gte": cutoff}}))
    if not rows:
        return {"count": 0, "avg_rating": None, "distribution": {}, "needs_response": 0}
    # Ten buckets, because the ratings are out of ten. This used to declare
    # five and then grow keys 6..10 on the fly, so the distribution was both
    # incomplete on an empty bucket and mislabelled on a full one.
    counts = {n: 0 for n in range(1, 11)}
    for r in rows:
        n = int(r.get("rating") or 0)
        if 1 <= n <= 10:
            counts[n] += 1
    avg = sum(int(r.get("rating") or 0) for r in rows) / len(rows)
    # Unhappy is the bottom half of the scale, not the bottom three of ten.
    needs_response = sum(1 for r in rows
                         if int(r.get("rating") or 0) <= NEEDS_RESPONSE_AT
                         and not r.get("owner_response"))
    return {
        "count": len(rows),
        "avg_rating": round(avg, 2),
        "distribution": counts,
        "needs_response": needs_response,
    }


@router.post("/api/owner/reviews/{review_id}/respond")
def respond(
    review_id: str,
    req: OwnerResponse,
    token_data: TokenData = Depends(require_role(["business_owner", "manager"])),
):
    review = _db.reviews.find_one({"id": review_id, "tenant_id": token_data.tenant_id})
    if not review:
        raise HTTPException(status_code=404, detail="Review not found")
    _db.reviews.update_one(
        {"id": review_id},
        {"$set": {
            "owner_response": req.response_text.strip(),
            "owner_responded_at": datetime.now(timezone.utc),
        }},
    )
    return {"ok": True}
