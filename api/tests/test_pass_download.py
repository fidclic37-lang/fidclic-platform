"""
Many iPhones download their card at the same second (load lab, 2026-12-09).

After a campaign push every iPhone asks for its new pass in the same minute,
many at once on one server. The small caches of the download were trimmed by
two of them at the same time: « dictionary changed size during iteration » or
a KeyError, and Wallet got a 500.

    1. the image cache and the other small ones are safe when many threads
       read, write and evict at once;
    2. a real HTTP download still answers the signed pass, 304 when the
       iPhone already has it, 401 with a wrong key, 404 for an unknown card.

Run: cd api && python3 tests/test_pass_download.py
"""
import asyncio
import base64
import datetime as dt
import json
import os
import sys
import threading

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
import mongomock  # noqa: E402

os.environ.setdefault("JWT_SECRET", "test-secret-pass-download")
os.environ["DISABLE_SEED"] = "1"
os.environ["APPLE_PASS_TYPE_ID"] = "pass.com.fidclic.test"
os.environ["APPLE_PASS_CERT_B64"] = base64.b64encode(b"cert").decode()
os.environ["APPLE_PASS_KEY_B64"] = base64.b64encode(b"key").decode()
os.environ["APPLE_TEAM_ID"] = "TEAMTEST01"
os.environ["APPLE_WWDR_B64"] = base64.b64encode(b"wwdr").decode()
passed = failed = 0


def check(label, cond, extra=""):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + (f" — {extra}" if extra and not cond else ""))


def image_cache_under_threads(W):
    print("\n1. The image cache, many threads at once")
    old_max, old_bytes, old_switch = W._IMG_CACHE_MAX, W._IMG_CACHE_BYTES, sys.getswitchinterval()
    W._IMG_CACHE.clear()
    W._IMG_CACHE_MAX, W._IMG_CACHE_BYTES = 6, 6 * 2000      # evicts all the time
    sys.setswitchinterval(1e-6)                              # threads swap as often as they can
    errors, built = [], []

    def worker(n):
        try:
            for i in range(400):
                k = (n * 7 + i) % 23                          # shared keys: hits, builds and evictions
                out = W._cached("lab_race", (k,), lambda k=k: (built.append(k), b"x" * (1500 + k))[1])
                if out != b"x" * (1500 + k):
                    errors.append(f"wrong image for {k}")
                    return
        except Exception as exc:                              # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")

    try:
        threads = [threading.Thread(target=worker, args=(n,)) for n in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(old_switch)
        size_ok = len(W._IMG_CACHE) <= W._IMG_CACHE_MAX
        W._IMG_CACHE_MAX, W._IMG_CACHE_BYTES = old_max, old_bytes
        W._IMG_CACHE.clear()
    check(f"16 threads × 400 reads: no error ({len(errors)}: {errors[:2]})", not errors)
    check("…every answer was the right image", not any("wrong" in e for e in errors))
    check("…and the cache kept its limit", size_ok)
    check("…images were really rebuilt after evictions (the test did evict)", len(built) > 23)

    W._IMG_CACHE.clear()
    a = W._cached("lab_one", ("same",), lambda: b"first")
    b = W._cached("lab_one", ("same",), lambda: b"second")
    check("a cached image is reused, not rebuilt", a == b == b"first")
    W._IMG_CACHE.clear()


def other_caches_under_threads(W):
    print("\n1b. The other small caches of a download, many threads at once")
    old_switch, old_db = sys.getswitchinterval(), W._db
    W._db = None                                              # memory only
    W._PKPASS_MEM.clear()
    sys.setswitchinterval(1e-6)
    errors = []

    def worker(n):
        try:
            for i in range(1500):
                W._pkpass_cache_put(f"S{n}-{i}", "k", b"pass")
        except Exception as exc:                              # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")
    try:
        threads = [threading.Thread(target=worker, args=(n,)) for n in range(16)]
        [t.start() for t in threads]
        [t.join() for t in threads]
    finally:
        sys.setswitchinterval(old_switch)
        W._db = old_db
    check(f"16 threads keep 24 000 signed passes: no error ({len(errors)}: {errors[:2]})", not errors)
    check("…and the 50 most recent at most are kept", len(W._PKPASS_MEM) <= 50, len(W._PKPASS_MEM))
    W._PKPASS_MEM.clear()

    d = {i: i for i in range(10)}
    W._trim(d, 4)
    check("the oldest entries leave first", list(d) == [6, 7, 8, 9], list(d))
    W._trim(d, 4)
    check("nothing leaves a cache within its limit", list(d) == [6, 7, 8, 9])
    W._trim(d, 0)
    check("a limit of zero empties it", d == {})
    W._trim(d, 3)
    check("an empty cache is fine", d == {})


def download_over_http():
    print("\n2. A real download")
    import httpx
    with mongomock.patch(servers=(("localhost", 27017),)):
        import server
        from features import wallet_passes as W
    routes = {(r.path, m) for r in server.app.routes for m in (getattr(r, "methods", None) or [])
              if getattr(r, "path", "").startswith("/api/passes/v1/passes/")}
    check(f"it serves GET and HEAD of the download ({sorted(routes)})",
          {("/api/passes/v1/passes/{pass_type_id}/{serial}", "GET"),
           ("/api/passes/v1/passes/{pass_type_id}/{serial}", "HEAD")} <= routes)

    image_cache_under_threads(W)
    other_caches_under_threads(W)

    db = server.db
    PT = "pass.com.fidclic.test"
    now = dt.datetime.now(dt.timezone.utc)
    db.tenants.insert_one({"id": "tpd", "slug": "tpd", "name": "Pass Down", "is_active": True,
                           "subscription_status": "active", "plan": "pro"})
    db.customers.insert_one({"id": "cpd", "tenant_id": "tpd", "barcode_id": "FT-PDOWN001", "name": "Iris",
                             "visits": 3, "points": 3, "created_at": now, "updated_at": now})
    W._sign_manifest = lambda manifest, pass_type=None: b"signature"     # no Apple certificate in tests

    def http(method, url, headers=None):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, headers=headers)
        return asyncio.new_event_loop().run_until_complete(run())

    auth = {"Authorization": "ApplePass " + W._auth_token("FT-PDOWN001")}
    r = http("GET", f"/api/passes/v1/passes/{PT}/FT-PDOWN001", auth)
    check(f"the pass: 200 ({r.status_code})", r.status_code == 200, r.text[:200])
    check(f"…a .pkpass ({r.headers.get('content-type')})", "pkpass" in (r.headers.get("content-type") or ""))
    check("…a zip (the signed pass)", r.content[:2] == b"PK")
    lm = r.headers.get("last-modified")
    check(f"…with its date ({lm})", bool(lm))
    r2 = http("GET", f"/api/passes/v1/passes/{PT}/FT-PDOWN001", {**auth, "If-Modified-Since": lm or ""})
    check(f"the same iPhone again: 304, nothing rebuilt ({r2.status_code})", r2.status_code == 304)
    r3 = http("HEAD", f"/api/passes/v1/passes/{PT}/FT-PDOWN001", auth)
    check(f"HEAD answers too ({r3.status_code})", r3.status_code in (200, 304))
    r4 = http("GET", f"/api/passes/v1/passes/{PT}/FT-PDOWN001", {"Authorization": "ApplePass nope-nope-nope"})
    check(f"a wrong key: 401 ({r4.status_code})", r4.status_code == 401)
    r5 = http("GET", f"/api/passes/v1/passes/{PT}/FT-NOBODY01", {"Authorization": "ApplePass " + W._auth_token("FT-NOBODY01")})
    check(f"an unknown card: 404 ({r5.status_code})", r5.status_code == 404)


def main():
    download_over_http()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
