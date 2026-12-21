"""
Libraries with known holes (security audit step 4, user 2026-12-21).

GitHub's Dependabot (turned on 2026-12-21) flagged, among others:
    · Pillow 10.4.0 — critical: heap overflows in JPEG / FlashPix / TIFF
      decoding (code execution from a crafted picture), Ghostscript argument
      injection, decompression-bomb bypasses. Fixed in 13.0.0. Owners upload
      pictures (card, campaigns, menus) and the server opens them.
    · PyJWT 2.8.0 — critical: asymmetric-key confusion bypass, empty HMAC key
      accepted via JWK, unbounded decoding DoS. Fixed in 2.15.0. Every login
      token and the Google / Apple sign-in go through it.

This file holds the floor (requirements and the installed library), and checks
what FidClic does with each library still works on the new versions: pictures
shrink, iPhone HEIC opens, a decompression bomb is refused, login tokens sign
and verify, and forged tokens are refused.

Run: cd api && /usr/local/bin/python3 tests/test_library_security.py
"""
import base64
import io
import os
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("JWT_SECRET", "test-secret-libs")
os.environ.pop("VERCEL", None)
API = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
passed = failed = 0

FLOOR = {"pillow": (13, 0, 0), "pyjwt": (2, 15, 0)}


def check(label, cond, detail=None):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + ("" if cond or detail is None else f"  → {str(detail)[:300]}"))


def vtuple(v):
    out = []
    for part in v.split(".")[:3]:
        digits = "".join(ch for ch in part if ch.isdigit())
        out.append(int(digits or 0))
    return tuple(out + [0] * (3 - len(out)))


def pins():
    got = {}
    for line in open(os.path.join(API, "requirements.txt"), encoding="utf-8"):
        line = line.split("#")[0].strip()
        if "==" in line:
            name, ver = line.split("==", 1)
            got[name.split("[")[0].strip().lower()] = ver.strip()
    return got


def versions():
    print("Versions")
    p = pins()
    for name, floor in FLOOR.items():
        check(f"requirements.txt pins {name} at {'.'.join(map(str, floor))} or newer ({p.get(name)})",
              name in p and vtuple(p[name]) >= floor, p.get(name))
    import PIL
    import jwt
    check(f"installed Pillow is safe ({PIL.__version__})", vtuple(PIL.__version__) >= FLOOR["pillow"])
    check(f"installed PyJWT is safe ({jwt.__version__})", vtuple(jwt.__version__) >= FLOOR["pyjwt"])


def pictures():
    print("Images (Pillow)")
    from PIL import Image
    from services import media

    big = Image.frombytes("RGB", (3000, 2000), os.urandom(3000 * 2000 * 3))   # a real photo's weight
    buf = io.BytesIO()
    big.save(buf, "PNG")
    raw = buf.getvalue()
    mime, small = media.shrink("image/png", raw)
    im = Image.open(io.BytesIO(small))
    check("a big owner photo shrinks to a lighter JPEG", mime == "image/jpeg" and len(small) < len(raw)
          and max(im.size) <= media.MAX_SIDE, (mime, len(small), len(raw), im.size))

    logo = Image.new("RGBA", (2400, 2400), (255, 0, 0, 0))
    buf = io.BytesIO()
    logo.save(buf, "PNG")
    raw = buf.getvalue() + b"\0" * max(0, media.SHRINK_ABOVE + 1 - len(buf.getvalue()))
    mime, small = media.shrink("image/png", raw)
    check("a transparent logo stays a PNG with its transparency", mime == "image/png"
          and Image.open(io.BytesIO(small)).mode in ("RGBA", "LA", "P"), mime)

    # A 64 000 × 64 000 PNG header with almost no data: opening it must not
    # allocate gigabytes or crash the function — shrink hands it back unchanged.
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    bomb = (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64000, 64000, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\0" * 4096)) + chunk(b"IEND", b""))
    bomb += b"\0" * (media.SHRINK_ABOVE + 1)
    t0 = time.time()
    mime, out = media.shrink("image/png", bomb)
    check("a decompression-bomb picture is handed back untouched, fast", out == bomb and time.time() - t0 < 3,
          round(time.time() - t0, 2))

    check("a file that is not a picture is handed back untouched",
          media.shrink("image/jpeg", b"not an image" * 100000) == ("image/jpeg", b"not an image" * 100000))

    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
        heif = pillow_heif.from_pillow(Image.new("RGB", (64, 48), (10, 120, 200)))
        buf = io.BytesIO()
        heif.save(buf, quality=80)
        back = Image.open(io.BytesIO(buf.getvalue()))
        back.load()
        check("an iPhone HEIC photo still opens (pillow-heif on the new Pillow)", back.size == (64, 48), back.size)
    except Exception as e:  # noqa: BLE001
        check("an iPhone HEIC photo still opens (pillow-heif on the new Pillow)", False, repr(e))

    from services import vision_image
    names = [n for n in dir(vision_image) if not n.startswith("_")]
    check("services/vision_image imports on the new Pillow", bool(names))


def tokens():
    print("Jetons (PyJWT)")
    import jwt
    import auth
    from datetime import timedelta

    good = auth.create_access_token({"sub": "owner@example.com", "role": "business_owner"}, timedelta(minutes=5))
    p = jwt.decode(good, auth._secret(), algorithms=[auth.ALGORITHM])
    check("a login token signs and verifies", p.get("sub") == "owner@example.com", p)

    def refused(tok, key=None):
        try:
            jwt.decode(tok, key or auth._secret(), algorithms=[auth.ALGORITHM])
            return False
        except jwt.PyJWTError:
            return True

    head = base64.urlsafe_b64encode(b'{"alg":"none","typ":"JWT"}').rstrip(b"=").decode()
    body = base64.urlsafe_b64encode(b'{"sub":"admin@example.com","role":"super_admin"}').rstrip(b"=").decode()
    check("an unsigned token (alg none) is refused", refused(f"{head}.{body}."))
    check("a token signed with another key is refused",
          refused(jwt.encode({"sub": "x", "role": "super_admin"}, "someone-elses-key", algorithm="HS256")))
    check("a tampered token is refused", refused(good[:-3] + ("AAA" if not good.endswith("AAA") else "BBB")))
    expired = jwt.encode({"sub": "x", "exp": 1}, auth._secret(), algorithm="HS256")
    check("an expired token is refused", refused(expired))
    check("a token with garbage in it is refused", refused("a.b.c") and refused("x" * 5000))


    # Google / Apple sign-in: an RS256 key must never verify an HS256 token
    # forged with that public key as the HMAC secret (key confusion).
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.hazmat.primitives import serialization
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_pem = priv.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    real = jwt.encode({"sub": "g", "aud": "app"}, priv, algorithm="RS256")
    check("an RS256 sign-in token verifies with its public key",
          jwt.decode(real, priv.public_key(), algorithms=["RS256"], audience="app").get("sub") == "g")
    try:
        forged = jwt.encode({"sub": "attacker", "aud": "app"}, pub_pem, algorithm="HS256")
    except Exception:  # noqa: BLE001 — newer PyJWT refuses to sign with a PEM as HMAC key
        forged = None
    if forged is None:
        check("PyJWT refuses to make a key-confusion token at all", True)
    else:
        try:
            jwt.decode(forged, priv.public_key(), algorithms=["RS256"], audience="app")
            check("a key-confusion token (HS256 with the public key) is refused", False)
        except jwt.PyJWTError:
            check("a key-confusion token (HS256 with the public key) is refused", True)

    from features import oauth
    check("features/oauth imports on the new PyJWT", hasattr(oauth, "router"), [n for n in dir(oauth) if not n.startswith("_")][:10])


def main():
    versions()
    pictures()
    tokens()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
