"""Welke versie van de app minimaal nodig is.

Waarom dit bestaat: in de winkel staat een versie die je niet meer wilt hebben —
omdat er een fout in zit die je gerepareerd hebt, of omdat de server iets vraagt
wat die versie niet kan. Zonder dit blijft iemand daar maanden op zitten, en
meldt hij een probleem dat allang weg is. Precies wat er nu gebeurde met een
gebruiker op build 6.

De regel staat in de database (`meta`), per platform, en is met één verzoek te
veranderen. De app vraagt hem op bij het opstarten.

**Wat het bewust NIET doet:** iemand buitensluiten omdat de server even niet
bereikbaar was. De app blokkeert alleen als hij een antwoord heeft gekregen én
daaruit blijkt dat hij te oud is. Geen antwoord betekent doorwerken.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Body, Depends, HTTPException

from ..db import SessionLocal
from ..deps import require_admin, optional_user
from ..models import Meta, User


router = APIRouter(tags=["app"])

META_SLEUTEL = "app_min_version"

# De seizoens-achtergrond die de beheerder voor iedereen aanzet. Eén waarde,
# geen platform-onderscheid: het is een sfeer, niet een technische eis.
META_ACHTERGROND = "app_background"
ACHTERGROND_MODI = ("off", "vuurwerk", "kerst", "confetti", "koningsdag",
                    "halloween", "sinterklaas", "valentijn", "pasen", "carnaval",
                    "auto")   # "auto" = de server kiest op datum (achtergrond_op_datum)

# Waar de app te halen is. Staat hier en niet in de app, zodat een verhuizing
# naar een ander adres geen nieuwe app-versie kost.
STORE = {
    "ios": "https://apps.apple.com/app/id6807401608",
    "android": "https://play.google.com/store/apps/details?id=com.jltamp.app",
}


def _lees(db) -> dict:
    rij = db.get(Meta, META_SLEUTEL)
    if not rij or not rij.value:
        return {}
    try:
        uit = json.loads(rij.value)
        return uit if isinstance(uit, dict) else {}
    except Exception:
        return {}


@router.get("/app/requirement")
def eis(platform: str = "", user: User | None = Depends(optional_user)):
    """Wat de app moet hebben om te mogen draaien.

    Zonder ingestelde eis komt er `minBuild: 0` terug — dan blokkeert er niets.
    Bewust ook zonder inloggen te bevragen: iemand die niet meer langs het
    inlogscherm komt omdat zijn versie te oud is, moet dat wél te horen krijgen.
    """
    db = SessionLocal()
    try:
        alles = _lees(db)
        p = (platform or "").strip().lower()
        eis = alles.get(p) or {}
        return {
            "platform": p,
            # Het buildnummer is de scheidsrechter: dat loopt altijd op, ook als
            # het versienummer blijft staan.
            "minBuild": int(eis.get("minBuild") or 0),
            "minVersion": str(eis.get("minVersion") or ""),
            "message": str(eis.get("message") or ""),
            "storeUrl": str(eis.get("storeUrl") or STORE.get(p) or ""),
        }
    finally:
        db.close()


@router.post("/app/requirement")
def zet_eis(
    platform: str = Body(..., embed=True),
    minBuild: int = Body(0, embed=True),
    minVersion: str = Body("", embed=True),
    message: str = Body("", embed=True),
    storeUrl: str = Body("", embed=True),
    user: User = Depends(require_admin),
):
    """Zet de ondergrens voor één platform. Alleen de beheerder.

    Voorbeeld: `{"platform":"ios","minBuild":7,"minVersion":"1.0.6"}` — daarmee
    kan niemand meer met build 6 verder.
    """
    p = (platform or "").strip().lower()
    if p not in ("ios", "android", "web"):
        raise HTTPException(400, "platform moet ios, android of web zijn")
    db = SessionLocal()
    try:
        alles = _lees(db)
        alles[p] = {
            "minBuild": int(minBuild or 0),
            "minVersion": (minVersion or "").strip(),
            "message": (message or "").strip()[:300],
            "storeUrl": (storeUrl or "").strip() or STORE.get(p, ""),
        }
        waarde = json.dumps(alles, ensure_ascii=False)
        rij = db.get(Meta, META_SLEUTEL)
        if rij:
            rij.value = waarde
        else:
            db.add(Meta(key=META_SLEUTEL, value=waarde))
        db.commit()
        return {"ok": True, **alles[p], "platform": p}
    finally:
        db.close()


# ── Seizoens-achtergrond ─────────────────────────────────────────────────────
#
# Eén knop voor de beheerder: zet een feestelijke live-achtergrond aan voor
# iedereen (vuurwerk met oud & nieuw, sneeuw met kerst, confetti, oranje met
# Koningsdag). "off" = uit, dan ziet elke gebruiker weer zijn eigen keuze.
def _lees_achtergrond(db) -> str:
    """De INSTELLING: een thema, "off", of "auto"."""
    rij = db.get(Meta, META_ACHTERGROND)
    mode = (rij.value if rij and rij.value else "").strip().lower()
    return mode if mode in ACHTERGROND_MODI else "off"


def _paaszondag(jaar: int) -> date:
    """Paaszondag ("Anonymous Gregorian", Meeus/Jones/Butcher) — dezelfde
    rekensom als frontend/src/feestdagen.ts."""
    a, b, c = jaar % 19, jaar // 100, jaar % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    maand = (h + l - 7 * m + 114) // 31
    dag = (h + l - 7 * m + 114) % 31 + 1
    return date(jaar, maand, dag)


def achtergrond_op_datum(d: date) -> str:
    """Welk thema hoort bij deze dag, voor de stand "auto". "off" = geen.

    Ruimer dan de begroeting op het beginscherm (die is alleen op de dag zelf):
    een sfeer mag een paar dagen of weken duren. De periodes staan ook in de
    uitleg in Beheer (beheer.achtergrondAutoNote) — pas die mee aan.
    """
    j, md = d.year, (d.month, d.day)
    if md in ((12, 31), (1, 1)):
        return "vuurwerk"
    if md == (12, 5):                 # alleen pakjesavond
        return "sinterklaas"
    if date(j, 12, 6) <= d <= date(j, 12, 26):
        return "kerst"
    if date(j, 10, 24) <= d <= date(j, 10, 31):
        return "halloween"
    if md == (2, 14):
        return "valentijn"
    # Koningsdag is 27 april, of de 26e als de 27e op zondag valt.
    if md == (4, 26 if date(j, 4, 27).weekday() == 6 else 27):
        return "koningsdag"
    p = _paaszondag(j)
    if p - timedelta(days=1) <= d <= p + timedelta(days=1):
        return "pasen"
    # Carnaval: zaterdag t/m dinsdag, zeven weken vóór Pasen.
    if p - timedelta(days=50) <= d <= p - timedelta(days=47):
        return "carnaval"
    return "off"


def _vandaag() -> date:
    """De datum hier, niet in UTC: om middernacht op 31 december moet het
    vuurwerk beginnen, niet een uur later. TZ uit de omgeving, anders Amsterdam."""
    try:
        return datetime.now(ZoneInfo(os.environ.get("TZ") or "Europe/Amsterdam")).date()
    except Exception:
        return datetime.now().date()


def achtergrond_status(db) -> dict:
    """Instelling én wat er nu werkelijk geldt (voor Beheer)."""
    instelling = _lees_achtergrond(db)
    actief = achtergrond_op_datum(_vandaag()) if instelling == "auto" else instelling
    return {"mode": instelling, "actief": actief}


@router.get("/app/background")
def achtergrond(user: User | None = Depends(optional_user)):
    """Welke seizoens-achtergrond er voor iedereen aanstaat.

    Tokenloos, net als /app/requirement: de app haalt dit bij het opstarten op,
    nog voordat er een gebruiker aan te pas komt. "off" = niets opleggen.
    """
    db = SessionLocal()
    try:
        st = achtergrond_status(db)
        # `mode` is wat de app laat zien (ook oudere apps kennen alleen dat
        # veld); met "auto" is dat het thema van vandaag. `auto` erbij voor wie
        # het wil weten.
        return {"mode": st["actief"], "auto": st["mode"] == "auto"}
    finally:
        db.close()


@router.post("/app/background")
def zet_achtergrond(
    mode: str = Body("off", embed=True),
    user: User = Depends(require_admin),
):
    """Zet de seizoens-achtergrond voor iedereen. Alleen de beheerder.

    `{"mode":"vuurwerk"}` zet het vuurwerk aan; `{"mode":"off"}` zet het uit.
    """
    m = (mode or "off").strip().lower()
    if m not in ACHTERGROND_MODI:
        raise HTTPException(400, f"mode moet een van {ACHTERGROND_MODI} zijn")
    db = SessionLocal()
    try:
        rij = db.get(Meta, META_ACHTERGROND)
        if rij:
            rij.value = m
        else:
            db.add(Meta(key=META_ACHTERGROND, value=m))
        db.commit()
        return {"ok": True, "mode": m}
    finally:
        db.close()
