"""Caisse (POS) plugs — one module per brand, all speaking base.py's shapes.

The common frame (connect, webhook door, dedupe, apply to the card, refunds,
nightly check, retries, status) lives in features/pos_connectors.py and is
written once. A new caisse is a new plug here: connect link, its tickets in
our shape, its signature, its nightly list, its customers.
"""
import os

from services.pos.base import PosError  # noqa: F401

# A plug that is not ready for the live shops stays hidden on Vercel (production
# AND previews, which share the production database) until its switch is set
# there. On a laptop and in the tests it is always on. User 2026-12-01: SumUp
# hidden until its payment is proven on SumUp's own servers.
SWITCHES = {"sumup": "SUMUP_ENABLED", "zelty": "ZELTY_ENABLED"}
_ON = ("1", "true", "on", "yes")


def adapters():
    """Every plug FidClic knows, by name."""
    from services.pos.square import SquareAdapter
    from services.pos.sumup import SumUpAdapter
    from services.pos.zelty import ZeltyAdapter
    return {"square": SquareAdapter, "sumup": SumUpAdapter, "zelty": ZeltyAdapter}


def offered(name: str) -> bool:
    """May shops see and use this caisse? (Paramètres › Caisse, connect, the till, the tick.)"""
    name = (name or "").strip().lower()
    if name not in adapters():
        return False
    flag = SWITCHES.get(name)
    if not flag or not os.environ.get("VERCEL"):
        return True
    return (os.environ.get(flag) or "").strip().lower() in _ON


def get(name: str):
    cls = adapters().get((name or "").strip().lower())
    return cls() if cls else None
