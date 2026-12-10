"""
A card costs what is NEW in it, not the whole workshop (load lab, 2026-12-10).

After a campaign thousands of iPhones fetch their new card in the same minute.
One new card took ~140 ms of processor, of which:

    · ~60 ms opening Apple's signing key — the same key, opened again and
      checked again for every card;
    · ~70 ms turning the diagonal sheen of the drawn strip (no photo): the
      same 2 250 px picture, rotated again for every number of stamps.

Both are made once per server now. What must not change: the signature is
still made by the right certificate (a renewed one is taken at once, a shop's
own one never mixes with another's), and the pictures keep every pixel.

Run: cd api && python3 tests/test_pass_build_cost.py
"""
import base64
import datetime as dt
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading

HERE = os.path.dirname(__file__)
sys.path.insert(0, os.path.join(HERE, ".."))
import mongomock  # noqa: E402

os.environ.setdefault("JWT_SECRET", "test-secret-pass-build")
os.environ["DISABLE_SEED"] = "1"
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from cryptography.hazmat.primitives.serialization import pkcs7  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402

import features.wallet_passes as W  # noqa: E402

passed = failed = 0


def check(label, cond, extra=""):
    global passed, failed
    cond = bool(cond)
    passed += cond
    failed += (not cond)
    print(("  ✓ " if cond else "  ✗ ") + label + (f" — {extra}" if extra and not cond else ""))


def make_cert(cn, password=None):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=30)).sign(key, hashes.SHA256()))
    enc = serialization.BestAvailableEncryption(password) if password else serialization.NoEncryption()
    return (cert.public_bytes(serialization.Encoding.PEM),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, enc))


def b64(b):
    return base64.b64encode(b).decode()


def use(cert, key, password=""):
    os.environ["APPLE_PASS_CERT_B64"], os.environ["APPLE_PASS_KEY_B64"] = b64(cert), b64(key)
    os.environ["APPLE_PASS_KEY_PASSWORD"] = password


def signers(sig):
    return {c.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value
            for c in pkcs7.load_der_pkcs7_certificates(sig)}


def openssl_ok(sig, data, cert):
    """The signature really is this certificate's, over these bytes (None without openssl)."""
    if not shutil.which("openssl"):
        return None
    with tempfile.TemporaryDirectory() as d:
        paths = {}
        for n, b in (("s", sig), ("d", data), ("c", cert)):
            paths[n] = os.path.join(d, n)
            with open(paths[n], "wb") as f:
                f.write(b)
        r = subprocess.run(["openssl", "smime", "-verify", "-binary", "-inform", "DER", "-in", paths["s"],
                            "-content", paths["d"], "-certfile", paths["c"], "-noverify", "-out", os.devnull],
                           capture_output=True)
        return r.returncode == 0


class KeyLoads:
    """Counts how many times a private key is opened."""

    def __enter__(self):
        self.n, self.real = 0, serialization.load_pem_private_key

        def counted(*a, **k):
            self.n += 1
            return self.real(*a, **k)
        serialization.load_pem_private_key = counted
        return self

    def __exit__(self, *a):
        serialization.load_pem_private_key = self.real


def signing():
    print("\n1. Apple's key is opened once, and the right one signs")
    wwdr, _ = make_cert("WWDR")
    os.environ["APPLE_PASS_TYPE_ID"], os.environ["APPLE_WWDR_B64"] = "pass.com.fidclic.test", b64(wwdr)
    c1, k1 = make_cert("First")
    use(c1, k1)
    with KeyLoads() as loads:
        sigs = [W._sign_manifest(b"manifest %d" % i) for i in range(5)]
    check("five cards open the key once", loads.n == 1, loads.n)
    check("each card has its own signature", len(set(sigs)) == 5)
    check("the pass certificate and Apple's are both inside", signers(sigs[0]) == {"First", "WWDR"}, signers(sigs[0]))
    good = openssl_ok(sigs[3], b"manifest 3", c1)
    check("openssl: the signature is good for its own card", good in (True, None))
    check("openssl: and refused for another card's", openssl_ok(sigs[3], b"manifest 4", c1) in (False, None))

    c2, k2 = make_cert("Renewed")
    use(c2, k2)
    with KeyLoads() as loads:
        s = W._sign_manifest(b"m")
    check("a renewed certificate signs the very next card", "Renewed" in signers(s) and "First" not in signers(s), signers(s))
    check("… with its own key, opened once", loads.n == 1 and openssl_ok(s, b"m", c2) in (True, None), loads.n)

    use(c1, k2)                                     # new key, old certificate: never the old key by mistake
    s = W._sign_manifest(b"m")
    check("the cached key belongs to these exact files (key swapped, certificate kept)",
          openssl_ok(s, b"m", c1) in (False, None))

    c3, k3 = make_cert("Locked", b"secret")
    use(c3, k3, "wrong")
    for i in (1, 2):
        try:
            W._sign_manifest(b"m")
            check(f"a wrong key password is refused ({i})", False)
        except Exception:
            check(f"a wrong key password is refused ({i})", True)
    use(c3, k3, "secret")
    check("the right password then works (a failure is not kept)", "Locked" in signers(W._sign_manifest(b"m")))
    use(c3, k3, "wrong")
    try:
        W._sign_manifest(b"m")
        check("a wrong password is refused even after the key was opened", False)
    except Exception:
        check("a wrong password is refused even after the key was opened", True)


def shops_own_certificate():
    print("\n2. A shop's own certificate")
    from features import wallet_identities as WI
    c0, k0 = make_cert("Common")
    use(c0, k0)
    a, b, a2 = make_cert("Shop A"), make_cert("Shop B"), make_cert("Shop A new")
    ids = {"pass.a": a, "pass.b": b}
    real = WI.identity_for_type
    WI.identity_for_type = lambda i: {"cert_pem": ids[i][0], "key_pem": ids[i][1]} if i in ids else None
    try:
        with KeyLoads() as loads:
            got = [signers(W._sign_manifest(b"m", p)) - {"WWDR"} for p in ("pass.a", "pass.b", None, "pass.a", "pass.b", None)]
        check("shop A, shop B and the common one never mix",
              got == [{"Shop A"}, {"Shop B"}, {"Common"}] * 2, got)
        check("three certificates, three keys opened", loads.n == 3, loads.n)
        ids["pass.a"] = a2
        check("shop A renews: its next card has the new one", "Shop A new" in signers(W._sign_manifest(b"m", "pass.a")))
        del ids["pass.b"]
        try:
            W._sign_manifest(b"m", "pass.b")
            check("a removed certificate no longer signs (503)", False)
        except Exception as exc:
            check("a removed certificate no longer signs (503)", getattr(exc, "status_code", None) == 503, exc)
    finally:
        WI.identity_for_type = real

    errs, out = [], []

    def work(i):
        try:
            for j in range(15):
                m = b"t%d-%d" % (i, j)
                out.append((m, W._sign_manifest(m)))
        except Exception as exc:
            errs.append(repr(exc))
    ths = [threading.Thread(target=work, args=(i,)) for i in range(12)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    check("12 threads sign 180 cards with the same key", not errs and len(out) == 180, errs[:1])
    check("… and every signature is good", all(openssl_ok(s, m, c0) in (True, None) for m, s in out[::9]))


def pictures():
    print("\n3. The drawn strip and poster: same pixels, the sheen turned once")
    from PIL import Image
    theme = {"surface_hex": "#1c1d22", "brand_hex": "#b85c38"}
    light = {"surface_hex": "#f6efe0", "brand_hex": "#356a4a"}
    turns = [0]
    real = Image.Image.rotate

    def counted(self, *a, **k):
        turns[0] += 1
        return real(self, *a, **k)
    W._sheen.cache_clear()
    first = {}
    Image.Image.rotate = counted
    try:
        for n in range(6):
            first[n] = W._make_strip(None, theme, n, 10, True, "Ce soir -20 %", "Sur tout")
        check("six strips turn the sheen once", turns[0] == 1, turns[0])
        poster = W._make_poster(None, theme)
        W._make_poster(None, light)
        check("two posters turn theirs once", turns[0] == 2, turns[0])
    finally:
        Image.Image.rotate = real
    W._make_strip(None, light, 2, 10, True)                 # other colours in between

    def fresh(fn, *a):
        W._sheen.cache_clear()
        return fn(*a)
    sha = lambda b: hashlib.sha1(b).hexdigest()[:10]        # noqa: E731
    check("a kept sheen draws exactly the same strip, for every number of stamps",
          all(sha(fresh(W._make_strip, None, theme, n, 10, True, "Ce soir -20 %", "Sur tout")) == sha(first[n])
              for n in (0, 3, 5)))
    check("and the same poster", sha(fresh(W._make_poster, None, theme)) == sha(poster))
    for W_, H_, size, angle in ((W.STRIP_W, W.STRIP_H, W.STRIP_W * 2, -35), (W.POSTER_W, W.POSTER_H, W.POSTER_H * 2, -30)):
        ref = Image.linear_gradient("L").resize((size, size)).rotate(angle, resample=Image.BICUBIC)
        ref = ref.crop(((ref.width - W_) // 2, (ref.height - H_) // 2, (ref.width + W_) // 2, (ref.height + H_) // 2))
        W._make_strip(None, theme, 1, 10, True)
        W._make_poster(None, theme)
        check(f"the sheen {W_}×{H_} is untouched after use", W._sheen(W_, H_, size, angle).tobytes() == ref.tobytes())
    a = Image.open(io.BytesIO(first[0])).convert("RGB")
    b = Image.open(io.BytesIO(W._make_strip(None, light, 0, 10, True))).convert("RGB")
    check("two shops' colours stay their own", a.getpixel((20, 20)) != b.getpixel((20, 20)))

    errs, got = [], []

    def work(n):
        try:
            got.append((n, W._make_strip(None, theme, n, 10, True, "Ce soir -20 %", "Sur tout")))
        except Exception as exc:
            errs.append(repr(exc))
    W._sheen.cache_clear()
    ths = [threading.Thread(target=work, args=(i % 6,)) for i in range(18)]
    [t.start() for t in ths]
    [t.join() for t in ths]
    check("18 strips drawn at once are all right", not errs and all(b == first[n] for n, b in got), errs[:1])


if __name__ == "__main__":
    W._db = mongomock.MongoClient().db
    signing()
    shops_own_certificate()
    pictures()
    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
