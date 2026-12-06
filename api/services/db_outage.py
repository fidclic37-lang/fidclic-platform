"""
A database that cannot be reached is an outage, not a bug (incident
2026-11-03: Atlas M0 at 502/500 connections, the login page said « mot de
passe incorrect »). server.py's exception handler turns it into a readable
503 when a ROUTE hits it; this outermost layer does the same when a
MIDDLEWARE hits it first (the closed-programme check on card pages and
Wallet passes, the plan guard's AI quota…) — there the handler never runs
and the client got a bare 500.

Only ConnectionFailure (ServerSelectionTimeout, AutoReconnect, NetworkTimeout,
WaitQueueTimeout, PoolCleared…): a query bug (OperationFailure) stays a 500.
Once the answer has started, nothing can be replaced: the error goes on up.
"""
import logging

from pymongo import errors as _errors
from starlette.responses import JSONResponse

DETAIL = "Service momentanément indisponible, réessayez dans quelques minutes."


def unavailable() -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": DETAIL, "code": "db_unavailable"},
                        headers={"Retry-After": "30"})


def _outage(exc: BaseException):
    """The ConnectionFailure inside exc, also when anyio wrapped it in a group."""
    if isinstance(exc, _errors.ConnectionFailure):
        return exc
    for inner in getattr(exc, "exceptions", None) or ():
        found = _outage(inner)
        if found is not None:
            return found
    cause = exc.__cause__ or exc.__context__
    if isinstance(cause, _errors.ConnectionFailure):
        return cause
    return None


class Middleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        started = False

        async def watch(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, watch)
        except BaseException as exc:  # noqa: BLE001 — only an outage is answered here
            found = _outage(exc)
            if found is None or started:
                raise
            logging.getLogger("fidclic.db").warning("database unreachable in a middleware on %s: %s",
                                                    scope.get("path"), type(found).__name__)
            await unavailable()(scope, receive, send)
