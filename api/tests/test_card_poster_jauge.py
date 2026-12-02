"""
Carte de fidélité, iOS 27 poster (user, 2026-10-11):
  • the photo covers the whole poster, as an iOS 27 poster does; « Ajuster »
    (poster_image_url) frames it, and Wallet ships exactly that frame;
  • the band under the fields: Apple's blur, or the owner's colour
    (footerBackgroundColor), as in Pass Designer;
  • the tampons are a text jauge under the QR (« ●●●○○○○○○○ »), nothing is
    painted over the photo; iOS 26 keeps its strip;
  • one tampon shape (● ★ ♥ ■ ◆) for every jauge: iOS 27 text, Google's row,
    the jauge painted in the iOS 26 strip and Google's banner;
  • Google: a jauge row only when the banner has none;
  • the « Aperçu » is faster: composed images are remembered.

Run: cd api && /usr/local/bin/python3 tests/test_card_poster_jauge.py
"""
from __future__ import annotations

import asyncio
import base64
import datetime as dt
import io
import json
import os
import sys
import time
import zipfile

import mongomock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def _selfsigned(cn: str):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(days=1))
            .not_valid_after(now + dt.timedelta(days=30)).sign(key, hashes.SHA256()))
    return key, cert


key, cert = _selfsigned("Pass Type ID: pass.com.fidclic.test")
_, wwdr = _selfsigned("Fake WWDR")
os.environ.update({
    "APPLE_PASS_TYPE_ID": "pass.com.fidclic.test",
    "APPLE_TEAM_ID": "TEAM123456",
    "APPLE_PASS_CERT_B64": base64.b64encode(cert.public_bytes(serialization.Encoding.PEM)).decode(),
    "APPLE_PASS_KEY_B64": base64.b64encode(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())).decode(),
    "APPLE_WWDR_B64": base64.b64encode(wwdr.public_bytes(serialization.Encoding.PEM)).decode(),
    "PASS_AUTH_SECRET": "test-secret",
    "DISABLE_SEED": "1",
})

with mongomock.patch(servers=(("localhost", 27017),)):
    import httpx
    from PIL import Image

    import auth as _auth
    import server
    from features import pass_designer as PD
    from features import wallet_passes as WP

    db = server.db
    db.tenants.insert_one({"id": "t1", "slug": "bloo-job", "name": "Bloo Job", "address": "1 rue Colbert, 37000 Tours"})
    db.card_templates.insert_one({
        "tenant_id": "t1", "surface_color": "#1E1B2E", "brand_color": "#D4AF37", "card_name": "BLOO JOB",
        "reward_threshold_stamps": 10, "reward_description": "Un café offert", "hero_mode": "none",
    })
    db.customers.insert_one({"id": "c1", "tenant_id": "t1", "barcode_id": "FT-JAUGE001", "name": "Marie Dupont",
                             "visits": 3, "points": 30, "tier": "bronze", "created_at": dt.datetime.now(dt.timezone.utc)})
    db.users.insert_one({"id": "u1", "email": "o@bloo.fr", "role": "business_owner", "tenant_id": "t1"})
    TOKEN = _auth.create_access_token({"sub": "o@bloo.fr", "role": "business_owner", "tenant_id": "t1"})
    H = {"Authorization": "Bearer " + TOKEN}

    passed = failed = 0

    def SP(x):                      # the jauge, a space between the tampons
        return " ".join(x)

    def check(label, cond):
        global passed, failed
        passed += bool(cond); failed += (not cond)
        print(("  ✓ " if cond else "  ✗ ") + label)

    def http(method, url, **kw):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app), base_url="http://test") as ac:
                return await ac.request(method, url, **kw)
        return asyncio.get_event_loop().run_until_complete(run())

    def setcard(**kw):
        db.card_templates.update_one({"tenant_id": "t1"}, {"$set": kw})

    def unset(*keys):
        db.card_templates.update_one({"tenant_id": "t1"}, {"$unset": {k: "" for k in keys}})

    def visits(n):
        db.customers.update_one({"id": "c1"}, {"$set": {"visits": n}})

    def pj():
        return WP.build_pass_json(WP._card_payload("FT-JAUGE001"))

    def field(block, key):
        return next((f for f in block if f["key"] == key), None)

    def bundle():
        return zipfile.ZipFile(io.BytesIO(WP.build_pkpass(WP._card_payload("FT-JAUGE001"))))

    def png_data(w, h, rgb, fmt="PNG"):
        b = io.BytesIO(); Image.new("RGB", (w, h), rgb).save(b, fmt)
        return f"data:image/{fmt.lower()};base64," + base64.b64encode(b.getvalue()).decode()

    def img(raw):
        return Image.open(io.BytesIO(raw)).convert("RGB")

    # ------------------------------------------------------------------
    print("\nThe text jauge")
    check("default: ●●●○○○○○○○", WP.jauge_text(3, 10, None) == SP("●●●○○○○○○○"))
    check("étoile: ★★★☆☆", WP.jauge_text(3, 5, "etoile") == SP("★★★☆☆"))
    check("carré: ■■□□", WP.jauge_text(2, 4, "carre") == SP("■■□□"))
    check("losange: ◆◇◇", WP.jauge_text(1, 3, "losange") == SP("◆◇◇"))
    check("cœur: the filled heart is forced to text (no red emoji)",
          WP.jauge_text(2, 3, "coeur") == "♥︎ ♥︎ ♡")
    check("a space between the tampons (user, 2026-10-12)", WP.jauge_text(2, 3, None) == "● ● ○")
    check("an unknown shape reads as the default", WP.jauge_text(1, 2, "pizza") == SP("●○"))
    check("0 tampons: all empty", WP.jauge_text(0, 4, None) == SP("○○○○"))
    check("full card: all filled", WP.jauge_text(10, 10, None) == SP("●" * 10))
    check("more tampons than the card: capped", WP.jauge_text(14, 10, None) == SP("●" * 10))
    check("negative never draws", WP.jauge_text(-2, 3, None) == SP("○○○"))
    check("no threshold: no jauge", WP.jauge_text(3, 0, None) is None)
    check("15 tampons still fit", WP.jauge_text(3, 15, None) == SP("●●●" + "○" * 12))
    check("16+ tampons: no jauge (one line cannot hold them)", WP.jauge_text(3, 16, None) is None)
    check("stamp_shape: only known keys", WP.stamp_shape({"stamp_shape": "etoile"}) == "etoile"
          and WP.stamp_shape({"stamp_shape": "x"}) is None and WP.stamp_shape({}) is None)

    # ------------------------------------------------------------------
    print("\niOS 27 poster: the jauge under the QR")
    visits(3)
    p = pj()
    pg = p["posterGeneric"]
    st = field(pg["primaryFields"], "stamps")
    check(f"the stamps field is the jauge ({st and st['value']})", st and st["value"] == SP("●●●○○○○○○○"))
    check(f"the count is in its label ({st and st['label']})", st and st["label"] == "TAMPONS · 3/10")
    check("it still notifies when a tampon is added", st and "%@" in st.get("changeMessage", ""))
    check("member first, jauge second (under the QR, in the band)",
          [f["key"] for f in pg["primaryFields"]][:2] == ["member", "stamps"])
    sc = field(p["storeCard"]["secondaryFields"], "stamps")
    check(f"iOS 26 keeps « 3 / 10 » ({sc and sc['value']})", sc and sc["value"] == "3 / 10")
    check("iOS 26 keeps its painted strip", {"strip.png", "strip@2x.png", "strip@3x.png"} <= set(bundle().namelist()))

    setcard(stamp_shape="etoile")
    st = field(pj()["posterGeneric"]["primaryFields"], "stamps")
    check(f"the owner's shape: ★ ({st['value']})", st["value"] == SP("★★★☆☆☆☆☆☆☆"))
    setcard(stamp_shape="coeur")
    check("cœur on the pass", field(pj()["posterGeneric"]["primaryFields"], "stamps")["value"].startswith("♥︎"))
    unset("stamp_shape")

    visits(10)
    st = field(pj()["posterGeneric"]["primaryFields"], "stamps")
    check(f"full card: every shape filled, 10/10 ({st['label']})", st["value"] == SP("●" * 10) and st["label"].endswith("10/10"))
    visits(0)
    check("new customer: empty jauge, 0/10",
          field(pj()["posterGeneric"]["primaryFields"], "stamps")["value"] == SP("○" * 10))
    visits(3)

    setcard(stamps_label="Cafés")
    check("the owner's stamps label leads the count",
          field(pj()["posterGeneric"]["primaryFields"], "stamps")["label"] == "CAFÉS · 3/10")
    unset("stamps_label")

    # the old switches no longer decide (user, 2026-10-12): the programme does
    setcard(show_meter=False, show_stamps=False, show_points=True)
    p = pj()
    prim = p["posterGeneric"]["primaryFields"]
    st = field(prim, "stamps")
    check("tampons programme: the jauge, whatever the old switches say",
          [f["key"] for f in prim] == ["member", "stamps"] and st["value"] == SP("●●●○○○○○○○"))
    check("…and no points, top right or anywhere", not any(f["key"] == "points" for g in ("headerFields", "primaryFields")
                                                         for f in p["posterGeneric"][g]))
    check("…and no « Récompense » added by itself", field(prim, "reward") is None
          and field(p["storeCard"]["secondaryFields"], "reward") is None)
    check("…it notifies on each new tampon", "%@" in st.get("changeMessage", ""))
    bp = field(p["posterGeneric"]["backFields"], "points")
    check("the balance stays on the back, so a parrainage's points still ring (Wallet notifies a field it knows)",
          bp is not None and bp["value"] == 30 and "%@" in bp.get("changeMessage", ""))
    setcard(stamps_change_message="Un tampon de plus : %@")
    check("the owner's tampon message is used", field(pj()["posterGeneric"]["primaryFields"], "stamps")["changeMessage"]
          == "Un tampon de plus : %@")
    unset("show_stamps", "show_meter", "show_points", "stamps_change_message")
    setcard(programme="points_visit")
    p = pj()
    check("points programme: the balance top right, no jauge, no tampons",
          p["posterGeneric"]["headerFields"][0]["key"] == "points"
          and not any(f["key"] in ("stamps", "jauge") for f in p["posterGeneric"]["primaryFields"])
          and field(p["storeCard"]["secondaryFields"], "stamps") is None)
    unset("programme")

    # ------------------------------------------------------------------
    print("\nThe reward: shown or not, under the QR or on the back")
    p = pj()
    back = [f["key"] for f in p["posterGeneric"]["backFields"]]
    check("default: on the back only (Prochaine récompense, Programme)", "next_reward" in back and "program" in back
          and field(p["posterGeneric"]["primaryFields"], "reward") is None)
    setcard(reward_place="front", reward_description="Une coupe offerte")
    p = pj()
    rf = field(p["posterGeneric"]["primaryFields"], "reward")
    check(f"« Sous le QR code »: the owner's words, as written ({rf})",
          rf is not None and rf["value"] == "Une coupe offerte" and rf["label"] == "RÉCOMPENSE")
    check("…between the member and the jauge", [f["key"] for f in p["posterGeneric"]["primaryFields"]] == ["member", "reward", "stamps"])
    check("…on iOS 26 too", field(p["storeCard"]["secondaryFields"], "reward")["value"] == "Une coupe offerte")
    setcard(reward_on_card=False)
    p = pj()
    back = [f["key"] for f in p["posterGeneric"]["backFields"]]
    check("« Non »: no reward on the front or the back", field(p["posterGeneric"]["primaryFields"], "reward") is None
          and field(p["storeCard"]["secondaryFields"], "reward") is None and "next_reward" not in back and "program" not in back)
    check("…a reward actually earned still says so (it is what notifies)", "pending_rewards" in back)
    unset("reward_on_card", "reward_place")
    setcard(programme="points_visit", reward_points=200, reward_description="1 boisson offerte")
    back = {f["key"]: f["value"] for f in pj()["posterGeneric"]["backFields"]}
    check(f"points programme: the back says points, not tampons ({back.get('program')})",
          back.get("program") == "1 boisson offerte dès 200 points." and "next_reward" not in back)
    unset("programme", "reward_points")
    setcard(reward_description="Un café offert")
    r = http("PUT", "/api/owner/card/settings", headers=H, json={"reward_on_card": True, "reward_place": "front"})
    tplr = db.card_templates.find_one({"tenant_id": "t1"})
    check(f"the settings save the reward's place ({r.status_code})", r.status_code == 200 and tplr["reward_place"] == "front")
    adv = http("GET", "/api/owner/card/settings", headers=H).json()["advanced"]
    check("…and read it back", adv["reward_on_card"] is True and adv["reward_place"] == "front")
    r = http("PUT", "/api/owner/card/settings", headers=H, json={"reward_place": "middle"})
    check(f"an unknown place is refused ({r.status_code})", r.status_code == 400)
    http("PUT", "/api/owner/card/settings", headers=H, json={"reward_place": "back"})

    setcard(reward_threshold_stamps=25)
    st = field(pj()["posterGeneric"]["primaryFields"], "stamps")
    check(f"25 tampons: the count in text, no jauge ({st['value']})", st["value"] == "3 / 25")
    setcard(reward_threshold_stamps=10)

    # ------------------------------------------------------------------
    print("\nThe poster: full bleed, nothing painted on it")
    setcard(hero_image_url=png_data(1600, 1000, (20, 120, 220), "JPEG"), hero_mode="image")
    bg = img(bundle().read("background@3x.png"))
    check("background is 1035×1515", bg.size == (1035, 1515))
    lo, mid = bg.getpixel((10, 1500)), bg.getpixel((517, 900))
    check(f"a landscape photo covers the card, edge to edge ({lo}, {mid})",
          all(abs(a - b) < 12 for a, b in zip(lo, (20, 120, 220))) and all(abs(a - b) < 12 for a, b in zip(mid, (20, 120, 220))))
    top = bg.getpixel((517, 10))
    check(f"a soft scrim at the top keeps the logo readable ({top})", top[2] < 200)
    row = [bg.getpixel((x, int(1515 * 0.205) + 12)) for x in range(0, 1035, 5)]
    check("no meter painted at the old place", not any(abs(r - 212) < 40 and abs(g - 175) < 40 and b < 100 for r, g, b in row))
    setcard(hero_image_url=png_data(600, 1400, (200, 30, 30)))
    bg = img(bundle().read("background@3x.png"))
    near = lambda px, c: max(abs(a - b) for a, b in zip(px, c)) <= 4  # noqa: E731 — 6 bits per colour in the signed pass
    check("a tall photo covers it too", near(bg.getpixel((5, 900)), (200, 30, 30)) and near(bg.getpixel((1030, 1510)), (200, 30, 30)))

    # « Ajuster »: the owner's frame, already poster-shaped, ships as is
    framed = Image.new("RGB", (1035, 1515), (10, 200, 10))
    for y in range(1200, 1515):
        for x in range(0, 1035, 1):
            framed.putpixel((x, y), (250, 250, 0))
    b = io.BytesIO(); framed.save(b, "PNG")
    setcard(poster_image_url="data:image/png;base64," + base64.b64encode(b.getvalue()).decode())
    bg = img(bundle().read("background@3x.png"))
    check("« Ajuster »: the framed image is the poster, pixel for pixel",
          near(bg.getpixel((517, 800)), (10, 200, 10)) and near(bg.getpixel((517, 1400)), (250, 250, 0)))
    check("…and the 1x / 2x are the same frame",
          img(bundle().read("background.png")).size == (345, 505) and img(bundle().read("background@2x.png")).size == (690, 1010))
    unset("poster_image_url")

    db.card_templates.update_one({"tenant_id": "t1"}, {"$unset": {"hero_image_url": ""}, "$set": {"hero_mode": "none"}})
    bg = img(bundle().read("background@3x.png"))
    check("no photo: the brand gradient, still full size", bg.size == (1035, 1515))

    # ------------------------------------------------------------------
    print("\nThe band under the fields: Flou Apple or a colour")
    check("default: no footerBackgroundColor (Apple's blur)", "footerBackgroundColor" not in pj())
    setcard(poster_footer_color="#7A1F3D")
    p = pj()
    check(f"a colour: footerBackgroundColor = {p.get('footerBackgroundColor')}",
          p.get("footerBackgroundColor") == "rgb(122, 31, 61)")
    setcard(poster_style=False)
    check("poster off: no footer colour (iOS 26 card only)", "footerBackgroundColor" not in pj())
    unset("poster_style")
    setcard(poster_footer_color="")
    check("« Flou Apple » again: the key is gone", "footerBackgroundColor" not in pj())

    r = http("PUT", "/api/owner/card/settings", headers=H, json={"poster_footer_color": "#12AB34", "stamp_shape": "losange"})
    check(f"settings save the footer colour and the shape ({r.status_code})", r.status_code == 200)
    tpl = db.card_templates.find_one({"tenant_id": "t1"})
    check("stored as given", tpl.get("poster_footer_color") == "#12AB34" and tpl.get("stamp_shape") == "losange")
    check("the pass takes both", pj().get("footerBackgroundColor") == "rgb(18, 171, 52)"
          and field(pj()["posterGeneric"]["primaryFields"], "stamps")["value"].startswith("◆ ◆ ◆ ◇"))
    r = http("GET", "/api/owner/card/settings", headers=H)
    adv = (r.json() or {}).get("advanced") or {}
    check("the settings page reads them back", adv.get("poster_footer_color") == "#12AB34" and adv.get("stamp_shape") == "losange")
    check("…with the 5 shapes to choose from",
          [s["key"] for s in adv.get("stamp_shapes", [])] == ["rond", "etoile", "coeur", "carre", "losange"]
          and all(s["full"] and s["empty"] and s["label"] for s in adv["stamp_shapes"]))
    check("the list shows ♥ without the text selector", next(s for s in adv["stamp_shapes"] if s["key"] == "coeur")["full"] == "♥")
    for bad in ("red", "#12AB3", "#GGGGGG", "javascript:1"):
        r = http("PUT", "/api/owner/card/settings", headers=H, json={"poster_footer_color": bad})
        check(f"a bad colour « {bad} » is refused ({r.status_code})", r.status_code == 400)
    r = http("PUT", "/api/owner/card/settings", headers=H, json={"stamp_shape": "pizza"})
    check(f"an unknown shape is refused ({r.status_code})", r.status_code == 400)
    r = http("PUT", "/api/owner/card/settings", headers=H, json={"stamp_shape": "", "poster_footer_color": ""})
    tpl = db.card_templates.find_one({"tenant_id": "t1"})
    check("both can be reset (\"\" = default)", r.status_code == 200 and not tpl.get("stamp_shape") and not tpl.get("poster_footer_color"))
    r = http("PUT", "/api/owner/card/settings", json={"stamp_shape": "rond"})
    check(f"no token: refused ({r.status_code})", r.status_code in (401, 403))
    staff = _auth.create_access_token({"sub": "s@bloo.fr", "role": "staff", "tenant_id": "t1"})
    r = http("PUT", "/api/owner/card/settings", headers={"Authorization": "Bearer " + staff}, json={"stamp_shape": "rond"})
    check(f"staff cannot change the card ({r.status_code})", r.status_code == 403)

    # ------------------------------------------------------------------
    print("\nThe painted jauge (iOS 26 strip, Google's banner) in the owner's shape")
    theme = WP.derive_colors({"surface_color": "#1E1B2E", "brand_color": "#FF0000"})

    def strip_red(shape, stamps=3):
        im = img(WP.compose_strip(None, theme, stamps, 10, True, shape=shape))
        y = WP.STRIP_H - 62 + 13 - 4
        return im, sum(1 for x in range(0, WP.STRIP_W) if im.getpixel((x, y))[0] > 200 and im.getpixel((x, y))[1] < 60)

    im, bars = strip_red(None)
    check(f"no shape chosen: the bars of before ({bars} red px)", bars > 200)
    counts = {}
    for shape in WP.STAMP_SHAPES:
        im3, n3 = strip_red(shape, 3)
        im7, n7 = strip_red(shape, 7)
        counts[shape] = (n3, n7)
        check(f"{shape}: painted, and fills with progress ({n3} < {n7})", 0 < n3 < n7)
    check("each shape draws differently", len({c[0] for c in counts.values()}) >= 4)
    _, full = strip_red("rond", 10)
    _, none = strip_red("rond", 0)
    check(f"0 tampons: nothing filled; 10: all filled ({none}, {full})", none == 0 and full > 0)
    im = img(WP.compose_strip(None, theme, 3, 10, True, shape="rond"))
    check("the strip keeps its size", im.size == (WP.STRIP_W, WP.STRIP_H))
    check("50 tampons still fit the strip", img(WP.compose_strip(None, theme, 12, 50, True, shape="etoile")).size == (1125, 432))
    setcard(stamp_shape="etoile")
    a = bundle().read("strip@3x.png")
    setcard(stamp_shape="carre")
    b2 = bundle().read("strip@3x.png")
    check("the iOS 26 strip follows the owner's shape", a != b2)
    unset("stamp_shape")

    # ------------------------------------------------------------------
    print("\nGoogle Wallet")
    def gobj():
        return WP._gw_object(WP._card_payload("FT-JAUGE001"))
    o = gobj()
    lp = o.get("secondaryLoyaltyPoints") or o.get("loyaltyPoints")
    check(f"banner « fidclic » (jauge in it): the row stays « 3 / 10 » ({lp})", lp["balance"]["string"] == "3 / 10")
    check("…no extra jauge module", not any(m["id"] == "jauge" for m in o["textModulesData"]))
    setcard(google_design={"hero": "none"})
    o = gobj()
    lp = o.get("secondaryLoyaltyPoints") or o.get("loyaltyPoints")
    check(f"no banner: the row is the jauge ({lp})", lp["balance"]["string"] == SP("●●●○○○○○○○") and lp["label"].endswith("3/10"))
    setcard(stamp_shape="coeur")
    lp = (lambda x: x.get("secondaryLoyaltyPoints") or x.get("loyaltyPoints"))(gobj())
    check("…in the owner's shape", lp["balance"]["string"].startswith("♥"))
    unset("stamp_shape")
    check("tampons programme on Google: no points row", "secondaryLoyaltyPoints" not in gobj()
          and not (gobj()["loyaltyPoints"]["label"] or "").startswith("Points"))
    setcard(stamps_label="Cafés")
    lp = (lambda x: x.get("secondaryLoyaltyPoints") or x.get("loyaltyPoints"))(gobj())
    check(f"the owner's label on Google too ({lp['label']})", lp["label"] == "Cafés · 3/10")
    unset("stamps_label")
    setcard(programme="points_visit")
    o = gobj()
    check("points programme on Google: the balance, no jauge", o["loyaltyPoints"]["label"] == "Points"
          and "secondaryLoyaltyPoints" not in o)
    unset("programme")
    setcard(google_design={"hero": "fidclic"}, stamp_shape="etoile")
    check("the banner's link changes with the shape (Google re-reads it)", gobj()["heroImage"]["sourceUri"]["uri"].endswith("-etoile"))
    unset("stamp_shape", "google_design")

    # ------------------------------------------------------------------
    print("\nPass Designer template")
    st = http("GET", "/api/owner/card/pass-designer/starter", headers=H).json()
    prog = next((f for f in st["pass"]["posterGeneric"]["primaryFields"] if f["key"] == "JAUGE"), None)
    check(f"the starter's progress is the jauge ({prog})", prog and prog["value"] == "{jauge}" and "{tampons}" in prog["label"])
    r = http("PUT", "/api/owner/card/pass-designer", headers=H,
             json={"name": "Mon design", "pass_json": json.dumps(st["pass"]), "images": st.get("image_data") or {},
                   "source": "editor"})
    check(f"saved ({r.status_code})", r.status_code == 200)
    p = pj()
    prog = field(p["posterGeneric"]["primaryFields"], "JAUGE")
    check(f"filled per customer: {prog and prog['value']} / {prog and prog['label']}",
          prog and prog["value"] == SP("●●●○○○○○○○") and prog["label"] == "TAMPONS · 3 / 10")
    check("…and it notifies", prog and "%@" in prog.get("changeMessage", ""))
    setcard(stamp_shape="carre")
    check("the template's jauge takes the shape too",
          field(pj()["posterGeneric"]["primaryFields"], "JAUGE")["value"] == SP("■■■□□□□□□□"))
    unset("stamp_shape")
    tpl_bg = PD.best(PD.images(PD.load("t1")), "background")
    files = WP.pass_files(WP._card_payload("FT-JAUGE001"))
    check("the template's background goes out untouched (nothing painted on it)",
          files.get("background@2x.png") == tpl_bg or files.get("background@3x.png") == PD.best(PD.images(PD.load("t1")), "background"))
    check("{jauge} and {tampons} are both placeholders", PD.PLACEHOLDERS.get("jauge") == "meter")
    http("DELETE", "/api/owner/card/pass-designer", headers=H)

    # 2026-10-12: a design made without a jauge (the user's « LOVES / ROLLS
    # ROYCE » one) showed no tampons at all on iOS 27
    def put_design(primary, footer=None):
        pg = {"headerFields": [{"key": "m", "label": "MEMBRE", "value": "{carte}"}], "primaryFields": primary,
              "footerFields": [{"key": "f", "value": "ROYALTY LIVES HERE"}], "backFields": []}
        raw = {"posterGeneric": pg, "barcodes": [{"format": "PKBarcodeFormatQR"}]}
        if footer:
            raw["footerBackgroundColor"] = footer
        r = http("PUT", "/api/owner/card/pass-designer", headers=H,
                 json={"name": "Royal", "pass_json": json.dumps(raw), "images": {}, "source": "editor"})
        assert r.status_code == 200, r.text
    # 2026-12-02 (user's iPhone, iOS 27, BLOO JOB): the jauge put in the footer's
    # second slot was NOT drawn — the « Loves ROLLS ROYCE » line hid the tampons.
    # Decided: the jauge always sits under the QR, beside the name; the owner's
    # extra line moves to the back (Détails), never lost.
    put_design([{"key": "name", "value": "{prenom}"}, {"key": "loves", "label": "LOVES", "value": "ROLLS ROYCE"}])
    pgd = pj()["posterGeneric"]
    prim, foot, back = pgd["primaryFields"], pgd["footerFields"], pgd["backFields"]
    j = field(prim, "jauge")
    check(f"a design without a jauge gets one under the QR, beside the name ({[f['key'] for f in prim]})",
          [f["key"] for f in prim] == ["name", "jauge"] and j["value"] == SP("●●●○○○○○○○")
          and j["label"] == "TAMPONS · 3/10" and "%@" in j["changeMessage"])
    check("…never in the footer (iOS 27 does not draw its second slot)", field(foot, "jauge") is None)
    lb = field(back, "loves")
    check(f"…the owner's extra line moves to the back, as written ({lb})",
          lb is not None and lb["label"] == "LOVES" and lb["value"] == "ROLLS ROYCE")
    check("…the design's footer text stays", [f["value"] for f in foot] == ["ROYALTY LIVES HERE"])
    check("…the moved line comes first on the back (before FidClic's own lines)", back[0]["key"] == "loves")
    check("…the iOS 26 card has the very same back (the line is there too)",
          pj()["storeCard"]["backFields"] == pj()["posterGeneric"]["backFields"])
    pv = http("POST", "/api/owner/wallet/preview", headers=H, json={"card": {}}).json()
    check(f"…the owner's preview shows what the iPhone shows ({[f['key'] for f in (pv.get('poster') or {}).get('primaryFields', [])]})",
          [f["key"] for f in pv["poster"]["primaryFields"]] == ["name", "jauge"])
    setcard(stamp_shape="coeur")
    check("…in the owner's shape", field(pj()["posterGeneric"]["primaryFields"], "jauge")["value"].startswith("♥"))
    unset("stamp_shape")
    put_design([])
    check("a design with no primary field: the jauge alone under the QR",
          [f["key"] for f in pj()["posterGeneric"]["primaryFields"]] == ["jauge"])
    put_design([{"key": "name", "value": "{prenom}"}, {"key": "loves", "label": "LOVES", "value": "ROLLS ROYCE"},
                {"key": "j", "label": "MES TAMPONS", "value": "{jauge}"}])
    pgd = pj()["posterGeneric"]
    check(f"the design's own {{jauge}} third: brought next to the name ({[f['key'] for f in pgd['primaryFields']]})",
          [f["key"] for f in pgd["primaryFields"]] == ["name", "j"] and field(pgd["backFields"], "loves") is not None)
    raw_foot_jauge = {"posterGeneric": {"primaryFields": [{"key": "name", "value": "{prenom}"},
                                                          {"key": "loves", "label": "LOVES", "value": "ROLLS ROYCE"}],
                                        "footerFields": [{"key": "f", "value": "ROYALTY LIVES HERE"},
                                                         {"key": "fj", "label": "TAMPONS", "value": "{jauge}"}],
                                        "backFields": [{"key": "loves", "label": "AU DOS", "value": "déjà là"}]},
                      "barcodes": [{"format": "PKBarcodeFormatQR"}]}
    r = http("PUT", "/api/owner/card/pass-designer", headers=H,
             json={"name": "Royal", "pass_json": json.dumps(raw_foot_jauge), "images": {}, "source": "editor"})
    assert r.status_code == 200, r.text
    pgd = pj()["posterGeneric"]
    check(f"the design's {{jauge}} in the footer moves under the QR ({[f['key'] for f in pgd['primaryFields']]})",
          [f["key"] for f in pgd["primaryFields"]] == ["name", "fj"] and field(pgd["footerFields"], "fj") is None)
    check("…the moved line and the design's own back line both stay",
          sum(f.get("value") == "ROLLS ROYCE" for f in pgd["backFields"]) == 1
          and any(f.get("value") == "déjà là" for f in pgd["backFields"]))
    # an owner key named like one of FidClic's back lines (« program »): one line, keys stay unique
    put_design([{"key": "name", "value": "{prenom}"}, {"key": "program", "label": "LOVES", "value": "ROLLS ROYCE"}])
    back = pj()["posterGeneric"]["backFields"]
    keys = [f["key"] for f in back]
    check(f"…a moved line never repeats a key on the back ({keys})",
          sum(f.get("value") == "ROLLS ROYCE" for f in back) == 1 and len(keys) == len(set(keys)))
    # a key repeated by hand (the helper itself): the moved line gets its own
    pg_t = {"primaryFields": [{"key": "a", "value": "x"}, {"key": "b", "value": "y"}],
            "backFields": [{"key": "b", "value": "z"}]}
    WP.keep_jauge_under_qr(pg_t, "● ○", "1 / 2", "TAMPONS · 1/2", "Tampons : %@")
    check(f"…the helper renames a taken key ({[f['key'] for f in pg_t['backFields']]})",
          [f["key"] for f in pg_t["backFields"]] == ["b_2", "b"] and pg_t["backFields"][0]["value"] == "y")
    put_design([{"key": "name", "value": "{prenom}"}, {"key": "loves", "label": "LOVES", "value": "ROLLS ROYCE"}])
    setcard(reward_place="front", reward_description="Une coupe offerte")
    prim = pj()["posterGeneric"]["primaryFields"]
    check(f"reward « Sous le QR code » with a design: name, reward, jauge ({[f['key'] for f in prim]})",
          [f["key"] for f in prim] == ["name", "reward", "jauge"])
    unset("reward_place")
    raw_head = {"posterGeneric": {"headerFields": [{"key": "hj", "label": "TAMPONS", "value": "{jauge}"}],
                                  "primaryFields": [{"key": "name", "value": "{prenom}"},
                                                    {"key": "loves", "label": "LOVES", "value": "ROLLS ROYCE"}]},
                "barcodes": [{"format": "PKBarcodeFormatQR"}]}
    r = http("PUT", "/api/owner/card/pass-designer", headers=H,
             json={"name": "Royal", "pass_json": json.dumps(raw_head), "images": {}, "source": "editor"})
    prim = pj()["posterGeneric"]["primaryFields"]
    check("the design's {jauge} in the header (drawn top right): the design is left as it is",
          [f["key"] for f in prim] == ["name", "loves"])
    put_design([{"key": "name", "value": "{prenom}"}])
    prim = pj()["posterGeneric"]["primaryFields"]
    check("a design with only the name: the jauge beside it, in the primary row",
          [f["key"] for f in prim] == ["name", "jauge"])
    put_design([{"key": "name", "value": "{prenom}"}, {"key": "loves", "label": "LOVES", "value": "ROLLS ROYCE"}])
    setcard(programme="points_visit")
    check("points programme: no jauge added to the design",
          not any(f.get("key") == "jauge" for g in ("primaryFields", "footerFields") for f in pj()["posterGeneric"].get(g) or []))
    check("…and the owner's two lines stay on the front",
          [f["key"] for f in pj()["posterGeneric"]["primaryFields"]] == ["name", "loves"])
    unset("programme")
    put_design([{"key": "name", "value": "{prenom}"}, {"key": "p", "label": "PROGRESSION", "value": "{tampons}"}])
    prim = pj()["posterGeneric"]["primaryFields"]
    check(f"a design showing « 3 / 10 » gets the jauge in that very field ({prim[1]})",
          len(prim) == 2 and prim[1]["key"] == "p" and prim[1]["value"] == SP("●●●○○○○○○○") and prim[1]["label"] == "TAMPONS · 3/10")
    put_design([{"key": "name", "value": "{prenom}"}, {"key": "j", "label": "MES TAMPONS", "value": "{jauge}"}])
    prim = pj()["posterGeneric"]["primaryFields"]
    check("a design with its own {jauge} is left alone (no second jauge)",
          len(prim) == 2 and prim[1]["label"] == "MES TAMPONS" and prim[1]["value"] == SP("●●●○○○○○○○"))
    put_design([{"key": f"k{i}", "label": f"L{i}", "value": f"v{i}"} for i in range(4)])
    prim = pj()["posterGeneric"]["primaryFields"]
    back = pj()["posterGeneric"]["backFields"]
    check(f"4 fields: the first one + the jauge, the 3 others on the back in order ({[f['key'] for f in prim]})",
          [f["key"] for f in prim] == ["k0", "jauge"] and [f["key"] for f in back][:3] == ["k1", "k2", "k3"])
    put_design([{"key": "name", "value": "{prenom}"}], footer="rgb(186,13,140)")
    check("the design's own footer colour is what iOS 27 draws",
          pj().get("footerBackgroundColor") == "rgb(186,13,140)")
    check("iOS 26 keeps FidClic's card with its strip", "storeCard" in pj())
    http("DELETE", "/api/owner/card/pass-designer", headers=H)

    # 2026-10-12: « Identité » is the one place for the logo and the photo —
    # a design is drawn with the card's own, the design's are only a fallback
    print("\nA design draws Identité's photo and logo")
    def b64img(w, h, rgb):
        b = io.BytesIO(); Image.new("RGB", (w, h), rgb).save(b, "PNG")
        return "data:image/png;base64," + base64.b64encode(b.getvalue()).decode()
    raw = {"posterGeneric": {"primaryFields": [{"key": "name", "value": "{prenom}"}]},
           "barcodes": [{"format": "PKBarcodeFormatQR"}]}
    r = http("PUT", "/api/owner/card/pass-designer", headers=H, json={
        "name": "Royal", "pass_json": json.dumps(raw), "source": "editor",
        "images": {"background@3x.png": b64img(1035, 1515, (200, 0, 0)), "primaryLogo@3x.png": b64img(300, 150, (0, 200, 0))}})
    check(f"design saved ({r.status_code})", r.status_code == 200)
    unset("hero_image_url", "poster_image_url", "logo_url")
    setcard(hero_mode="none")
    f = WP.pass_files(WP._card_payload("FT-JAUGE001"))
    check("no photo in Identité: the design's own background", img(f["background@3x.png"]).getpixel((500, 900)) == (200, 0, 0))
    def has_colour(raw, test):          # the poster's logo carries the shop's name beside it (#217)
        im = img(raw)
        return sum(1 for x in range(0, im.width, 3) for y in range(0, im.height, 3) if test(im.getpixel((x, y)))) > 20
    check("no logo in Identité: the design's own logo", has_colour(f["primaryLogo@3x.png"], lambda p: p[1] > 150 and p[0] < 60 and p[2] < 60))
    setcard(hero_image_url=png_data(1600, 1000, (0, 0, 200), "JPEG"), hero_mode="image",
            logo_url=b64img(200, 200, (250, 250, 0)))
    f = WP.pass_files(WP._card_payload("FT-JAUGE001"))
    bgp = img(f["background@3x.png"]).getpixel((500, 900))
    check(f"Identité's photo covers the design's poster ({bgp})", bgp[2] > 180 and bgp[0] < 40)
    check("…every size", img(f["background.png"]).size == (345, 505) and img(f["background@2x.png"]).size == (690, 1010))
    yellow = lambda p: p[0] > 200 and p[1] > 200 and p[2] < 60          # noqa: E731
    check("Identité's logo is the poster's logo", has_colour(f["primaryLogo@3x.png"], yellow)
          and not has_colour(f["primaryLogo@3x.png"], lambda p: p[1] > 150 and p[0] < 60 and p[2] < 60))
    check("…and the iOS 26 logo", has_colour(f["logo@3x.png"], yellow))
    framed = b64img(1035, 1515, (10, 120, 10))
    setcard(poster_image_url=framed)
    f = WP.pass_files(WP._card_payload("FT-JAUGE001"))
    check("« Ajuster »'s frame is the design's poster", img(f["background@3x.png"]).getpixel((500, 900)) == (10, 120, 10))
    pv = http("POST", "/api/owner/wallet/preview", headers=H, json={"card": {}, "visits": 3, "design": {}}).json()
    check("the preview shows it too", bool(pv["images"].get("background")) and pv["images"].get("primaryLogo"))
    unset("poster_image_url", "hero_image_url", "logo_url")
    http("DELETE", "/api/owner/card/pass-designer", headers=H)

    # 2026-10-12: « fields mein jo bhi hai woh directly card mein dikhni
    # chahiye » — a Pass Designer key (CUST_NAME, CUST_ID) no longer hides the
    # field's text: it is shown as its placeholder, and what is typed shows
    print("\nThe design's fields show what the card shows")
    soe = {"posterGeneric": {
        "headerFields": [{"key": "CUST_ID", "label": "MEMBRE", "value": "1234"}],
        "primaryFields": [{"key": "CUST_NAME", "value": "SPIRIT OF ECSTACY"}, {"key": "", "label": "LOVES", "value": "ROLLS ROYCE"}]},
        "logoText": "ROYAL TRIM", "barcodes": [{"format": "PKBarcodeFormatQR"}]}
    r = http("PUT", "/api/owner/card/pass-designer", headers=H, json={"name": "SOE", "pass_json": json.dumps(soe), "images": {}})
    full = http("GET", "/api/owner/card/pass-designer?full=1", headers=H).json()
    pgx = full["pass"]["posterGeneric"]
    check(f"import: CUST_ID's sample text is shown as {{carte}} ({pgx['headerFields'][0]['value']})",
          pgx["headerFields"][0]["value"] == "{carte}")
    check(f"import: CUST_NAME's sample text is shown as {{nom}} ({pgx['primaryFields'][0]['value']})",
          pgx["primaryFields"][0]["value"] == "{nom}")
    check("…the business's own text untouched", pgx["primaryFields"][1]["value"] == "ROLLS ROYCE")
    check("import: the design's logoText is dropped (the name is Identité's)", "logoText" not in full["pass"])
    p = pj()
    check("the card: the customer's name and card number, as the editor now says",
          p["posterGeneric"]["primaryFields"][0]["value"] == "Marie Dupont" and p["posterGeneric"]["headerFields"][0]["value"] == "FT-JAUGE001")
    check("the shop's name is Identité's, whatever the design said", p.get("logoText") != "ROYAL TRIM")
    # the owner now types over it: the card shows exactly that
    pgx["primaryFields"][0]["value"] = "SPIRIT OF ECSTACY"
    r = http("PUT", "/api/owner/card/pass-designer", headers=H, json={"name": "SOE", "pass_json": json.dumps(full["pass"]),
                                                                      "images": {}, "source": "editor"})
    p = pj()
    check(f"typed text on a CUST_NAME key is what the card shows ({p['posterGeneric']['primaryFields'][0]['value']})",
          p["posterGeneric"]["primaryFields"][0]["value"] == "SPIRIT OF ECSTACY")
    check("…and the preview agrees", http("POST", "/api/owner/wallet/preview", headers=H, json={
        "card": {}, "visits": 3, "design": {"pass": full["pass"], "images": {}, "options": {}}}).json()
        ["pass_json"]["posterGeneric"]["primaryFields"][0]["value"] == "SPIRIT OF ECSTACY")
    # an older design, saved before (no « literal » flag): its key still fills
    db.card_templates.update_one({"tenant_id": "t1"}, {"$unset": {"pass_designer.literal": ""},
                                                      "$set": {"pass_designer.pass": soe}})
    p = pj()
    check("an older design still shows the customer's name on the card",
          p["posterGeneric"]["primaryFields"][0]["value"] == "Marie Dupont")
    full = http("GET", "/api/owner/card/pass-designer?full=1", headers=H).json()
    check("…and opens in the editor as {nom} / {carte}, so the editor matches the card",
          full["pass"]["posterGeneric"]["primaryFields"][0]["value"] == "{nom}"
          and full["pass"]["posterGeneric"]["headerFields"][0]["value"] == "{carte}")
    check("a lone {points} keeps the number for Wallet", isinstance(PD._fields([{"key": "x", "value": "{points}"}],
                                                                              {"points": 70})[0]["value"], int))
    http("DELETE", "/api/owner/card/pass-designer", headers=H)

    # an imported template: its photo and logo land in Identité, to be framed there
    r = http("PUT", "/api/owner/card/pass-designer", headers=H, json={
        "name": "Import", "pass_json": json.dumps(raw),
        "images": {"background@2x.png": b64img(690, 1010, (90, 40, 140)), "primaryLogo@2x.png": b64img(200, 100, (1, 2, 3))}})
    tplx = db.card_templates.find_one({"tenant_id": "t1"})
    check(f"import: the template's photo becomes the card's poster photo ({r.status_code})",
          r.status_code == 200 and (tplx.get("poster_image_url") or "").startswith("/api/media/"))
    check("import: its logo becomes the card's, the card having none", (tplx.get("logo_url") or "").startswith("data:image/"))
    setcard(logo_url=b64img(100, 100, (250, 250, 0)))
    keep = db.card_templates.find_one({"tenant_id": "t1"})["logo_url"]
    http("PUT", "/api/owner/card/pass-designer", headers=H, json={
        "name": "Import 2", "pass_json": json.dumps(raw), "images": {"primaryLogo@2x.png": b64img(200, 100, (1, 2, 3))}})
    check("import: a logo the card already has is kept", db.card_templates.find_one({"tenant_id": "t1"})["logo_url"] == keep)
    unset("poster_image_url", "logo_url")
    http("DELETE", "/api/owner/card/pass-designer", headers=H)

    # « Texte d'accueil sur la carte » (2026-10-12): it reached the preview only
    r = http("PUT", "/api/owner/card/settings", headers=H, json={"welcome_text": "Bienvenue chez nous ✨"})
    back = pj()["storeCard"]["backFields"]
    check(f"the welcome text is on the back of the real pass ({r.status_code})",
          any(f.get("key") == "tagline" and f["value"] == "Bienvenue chez nous ✨" for f in back))
    adv = http("GET", "/api/owner/card/settings", headers=H).json()
    check("…and the page reads it back", (adv.get("design") or adv).get("welcome_text") == "Bienvenue chez nous ✨")
    # a welcome text saved before the fix (welcome_text only, no tagline) still shows
    db.card_templates.update_one({"tenant_id": "t1"}, {"$set": {"welcome_text": "Welcome."}, "$unset": {"tagline": ""}})
    check("a welcome text saved before the fix is on the back too",
          any(f.get("key") == "tagline" and f["value"] == "Welcome." for f in pj()["storeCard"]["backFields"]))

    # ------------------------------------------------------------------
    print("\nThe « Aperçu »: the editor's draft, and fast")
    r = http("POST", "/api/owner/wallet/preview", headers=H,
             json={"card": {"stamp_shape": "etoile", "poster_footer_color": "#334455"}, "visits": 3, "design": {}})
    d = r.json()
    pg = d["pass_json"]["posterGeneric"]
    check(f"the unsaved shape shows on the preview ({r.status_code})",
          field(pg["primaryFields"], "stamps")["value"] == SP("★★★☆☆☆☆☆☆☆"))
    check("the unsaved footer colour too", d["pass_json"].get("footerBackgroundColor") == "rgb(51, 68, 85)")
    check("the preview ships the poster background", (d.get("images") or {}).get("background", "").startswith("data:image/jpeg"))
    r = http("POST", "/api/owner/wallet/google-preview", headers=H,
             json={"card": {"stamp_shape": "carre", "google_design": {"hero": "none"}}, "visits": 3})
    o = r.json()["object"]
    lp = o.get("secondaryLoyaltyPoints") or o.get("loyaltyPoints")
    check(f"Google's preview shows the jauge when no banner ({lp['balance']['string']})", lp["balance"]["string"] == SP("■■■□□□□□□□"))

    photo = png_data(1600, 1000, (90, 140, 60), "JPEG")
    body = {"card": {"hero_image_url": photo, "hero_mode": "image", "card_name": "A"}, "visits": 3, "design": {}}
    WP._IMG_CACHE.clear()
    t0 = time.perf_counter(); http("POST", "/api/owner/wallet/preview", headers=H, json=body); cold = time.perf_counter() - t0
    body["card"]["card_name"] = "AB"            # typing the name: same images
    t0 = time.perf_counter(); r2 = http("POST", "/api/owner/wallet/preview", headers=H, json=body); warm = time.perf_counter() - t0
    check(f"typing does not rebuild the images: {cold:.2f}s → {warm:.2f}s", warm < cold * 0.6)
    check("…and the preview is still right (the name now in the logo)", r2.status_code == 200
          and "logoText" not in r2.json()["pass_json"] and r2.json()["images"].get("logo"))
    body["card"]["stamp_shape"] = "coeur"       # a real change is new work, not a stale image
    s1 = http("POST", "/api/owner/wallet/preview", headers=H, json=body).json()["images"].get("strip")
    body["card"]["stamp_shape"] = "rond"
    s2 = http("POST", "/api/owner/wallet/preview", headers=H, json=body).json()["images"].get("strip")
    check("a changed shape is a new strip (the memory never serves a stale one)", s1 and s2 and s1 != s2)
    WP._IMG_CACHE.clear()
    for i in range(WP._IMG_CACHE_MAX + 20):
        WP.compose_poster(None, {"surface_hex": "#%06x" % (i * 7919 % 0xFFFFFF), "brand_hex": "#D4AF37"})
    check(f"the memory stays bounded ({len(WP._IMG_CACHE)} ≤ {WP._IMG_CACHE_MAX})", len(WP._IMG_CACHE) <= WP._IMG_CACHE_MAX)

    print(f"\n{passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)
