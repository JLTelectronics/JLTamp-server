"""Muziekbingo van de week, samen.

De kaart zelf rekent de app uit (frontend/src/services/bingo.ts): welke acht
opdrachten er deze week op staan hangt alleen van het weeknummer af, dus
iedereen heeft dezelfde kaart. Wat hier bij komt is het vergelijken: een
groepje vrienden (met een code van zes tekens) ziet elkaars voortgang, en
wie als eerste een rij of een volle kaart had.

- **Alleen wat nodig is.** Per lid per week: welke opdrachten af zijn, hoeveel
  rijen, en wanneer de eerste rij en de volle kaart vielen. Niet wélke nummers
  het afvinkten — dat blijft op je eigen kaart.
- **Zelf meedoen.** Je komt alleen in een groep door hem te maken of de code
  in te voeren; eruit gaan kan altijd.
- Bewaard in één klein JSON-bestand in DATA_DIR; voortgang van oude weken
  ruimt zichzelf op.

Opgenomen in de router van spel.py (die staat al in main.py).
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import secrets
import threading
import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from .. import config
from ..db import SessionLocal
from ..deps import require_user
from ..models import User

router = APIRouter(tags=["bingo"])

_BESTAND = config.DATA_DIR / "bingo_samen.json"
_SLOT = threading.RLock()
_TEKENS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # geen 0/O en 1/I
CODE_LENGTE = 6
MAX_GROEPEN_PER_LID = 10
MAX_LEDEN = 30
WEKEN_BEWAREN = 4
_WEEK_RE = re.compile(r"^(\d{4})-(\d{1,2})$")
_ID_RE = re.compile(r"^[a-z]{2,20}$")


def _lees() -> dict:
    try:
        d = json.loads(_BESTAND.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            d.setdefault("groepen", {})
            d.setdefault("voortgang", {})
            return d
    except FileNotFoundError:
        pass
    except Exception:
        pass
    return {"groepen": {}, "voortgang": {}}


def _schrijf(d: dict) -> None:
    tijdelijk = _BESTAND.with_suffix(".tmp")
    tijdelijk.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    tijdelijk.replace(_BESTAND)


def _week_nu() -> tuple[int, int]:
    j, w, _ = _dt.date.today().isocalendar()
    return j, w


def _week(tekst: str | None) -> str:
    """De week van de app ('2026-52'). Mag één week van die van de server
    afwijken: rond maandag middernacht verschillen tijdzones."""
    j, w = _week_nu()
    if not tekst:
        return f"{j}-{w}"
    m = _WEEK_RE.match(tekst.strip())
    if not m:
        raise HTTPException(400, "Onbekende week")
    jj, ww = int(m.group(1)), int(m.group(2))
    try:
        dag = _dt.date.fromisocalendar(jj, ww, 1)
    except ValueError:
        raise HTTPException(400, "Onbekende week")
    if abs((dag - _dt.date.fromisocalendar(j, w, 1)).days) > 7:
        raise HTTPException(400, "Dat is niet deze week")
    return f"{jj}-{ww}"


def _mag(user: User) -> None:
    if not getattr(user, "is_active", True) or getattr(user, "is_review", False):
        raise HTTPException(403, "Samen bingo staat uit")


def _opruimen(d: dict) -> None:
    weken = sorted(d["voortgang"].keys(), key=lambda k: tuple(int(x) for x in k.split("-")))
    for k in weken[:-WEKEN_BEWAREN]:
        d["voortgang"].pop(k, None)


def _wie(ids: set[int]) -> dict[int, dict]:
    db = SessionLocal()
    try:
        uit = {}
        for uid in ids:
            u = db.get(User, uid)
            if u is None:
                continue
            naam = (getattr(u, "display_name", "") or "").strip().split(" ")[0][:18] or "Speler"
            uit[uid] = {"naam": naam, "foto": f"/users/{uid}/thumb" if getattr(u, "thumb_path", None) else None}
        return uit
    finally:
        db.close()


def _stand(d: dict, user: User, week: str) -> dict:
    mijn = [(c, g) for c, g in d["groepen"].items() if user.id in g.get("leden", [])]
    mijn.sort(key=lambda cg: cg[1].get("sinds", 0))
    alle_leden = {uid for _, g in mijn for uid in g["leden"]}
    namen = _wie(alle_leden)
    vg = d["voortgang"].get(week, {})
    groepen = []
    for code, g in mijn:
        leden = []
        for uid in g["leden"]:
            if uid not in namen:
                continue
            v = vg.get(str(uid)) or {}
            leden.append({
                **namen[uid],
                "ik": uid == user.id,
                "af": list(v.get("af") or []),
                "aantal": len(v.get("af") or []) + 1,   # het gratis vakje telt mee
                "lijnen": int(v.get("lijnen") or 0),
                "lijnOm": v.get("lijnOm"),
                "volOm": v.get("volOm"),
                "bijgewerkt": v.get("bij"),
            })
        # Wie een volle kaart heeft eerst (vroegste eerst), dan wie een rij
        # heeft (vroegste eerst), dan op aantal vakjes.
        groot = float("inf")
        leden.sort(key=lambda l: (l["volOm"] is None, l["volOm"] or groot,
                                  l["lijnOm"] is None, l["lijnOm"] or groot,
                                  -l["aantal"], l["naam"].lower()))
        eerste_lijn = min((l["lijnOm"] for l in leden if l["lijnOm"]), default=None)
        eerste_vol = min((l["volOm"] for l in leden if l["volOm"]), default=None)
        for l in leden:
            l["eersteLijn"] = bool(eerste_lijn and l["lijnOm"] == eerste_lijn)
            l["eersteVol"] = bool(eerste_vol and l["volOm"] == eerste_vol)
        groepen.append({"code": code, "naam": g.get("naam") or "", "eigenaar": g.get("eigenaar") == user.id,
                        "leden": leden})
    return {"week": week, "groepen": groepen}


@router.get("/bingo/samen")
def stand(week: str | None = None, user: User = Depends(require_user)):
    _mag(user)
    w = _week(week)
    with _SLOT:
        return _stand(_lees(), user, w)


class VoortgangBody(BaseModel):
    week: str
    af: list[str] = []
    lijnen: int = 0
    # Wanneer de eerste rij en de volle kaart vielen (epoch-seconden, het
    # moment dat het laatste vakje ervan afvinkte).
    lijnOm: float | None = None
    volOm: float | None = None


@router.post("/bingo/samen/voortgang")
def voortgang(body: VoortgangBody, user: User = Depends(require_user)):
    """Je eigen kaart van deze week, zoals de app hem uitrekende."""
    _mag(user)
    w = _week(body.week)
    af = sorted({a for a in body.af if isinstance(a, str) and _ID_RE.match(a)})[:8]
    jj, ww = (int(x) for x in w.split("-"))
    begin = time.mktime(_dt.date.fromisocalendar(jj, ww, 1).timetuple()) - 86400   # ruim: tijdzones
    eind = min(time.time() + 300, begin + 9 * 86400)

    def moment(x: float | None) -> float | None:
        if x is None:
            return None
        try:
            x = float(x)
        except (TypeError, ValueError):
            return None
        return round(x) if begin <= x <= eind else None

    with _SLOT:
        d = _lees()
        # Alleen bewaren voor wie in een groep zit: anders hoeft niemand het te weten.
        if not any(user.id in g.get("leden", []) for g in d["groepen"].values()):
            return _stand(d, user, w)
        lijnen = max(0, min(8, int(body.lijnen or 0)))
        oud = d["voortgang"].setdefault(w, {}).get(str(user.id)) or {}
        lijn_om = moment(body.lijnOm) if lijnen > 0 else None
        vol_om = moment(body.volOm) if len(af) >= 8 else None
        # Een eerder moment blijft staan (een vakje gaat niet meer uit).
        if oud.get("lijnOm") and lijn_om:
            lijn_om = min(lijn_om, oud["lijnOm"])
        if oud.get("volOm") and vol_om:
            vol_om = min(vol_om, oud["volOm"])
        d["voortgang"][w][str(user.id)] = {"af": af, "lijnen": lijnen, "lijnOm": lijn_om, "volOm": vol_om,
                                          "bij": round(time.time())}
        _opruimen(d)
        _schrijf(d)
        return _stand(d, user, w)


class GroepBody(BaseModel):
    naam: str = ""


def _nieuwe_code(d: dict) -> str:
    while True:
        c = "".join(secrets.choice(_TEKENS) for _ in range(CODE_LENGTE))
        if c not in d["groepen"]:
            return c


def _code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())[:CODE_LENGTE]


@router.post("/bingo/samen/groep")
def maak_groep(body: GroepBody | None = None, week: str | None = None, user: User = Depends(require_user)):
    _mag(user)
    w = _week(week)
    naam = " ".join(str((body.naam if body else "") or "").split())[:30]
    with _SLOT:
        d = _lees()
        if sum(1 for g in d["groepen"].values() if user.id in g.get("leden", [])) >= MAX_GROEPEN_PER_LID:
            raise HTTPException(429, "Je zit al in veel groepen")
        code = _nieuwe_code(d)
        d["groepen"][code] = {"naam": naam, "eigenaar": user.id, "leden": [user.id], "sinds": round(time.time())}
        _schrijf(d)
        return {"code": code, **_stand(d, user, w)}


@router.post("/bingo/samen/groep/{code}/lid")
def word_lid(code: str, week: str | None = None, user: User = Depends(require_user)):
    _mag(user)
    w = _week(week)
    c = _code(code)
    with _SLOT:
        d = _lees()
        g = d["groepen"].get(c)
        if g is None:
            raise HTTPException(404, "Die code kennen we niet")
        if user.id not in g["leden"]:
            if len(g["leden"]) >= MAX_LEDEN:
                raise HTTPException(429, "Deze groep zit vol")
            if sum(1 for x in d["groepen"].values() if user.id in x.get("leden", [])) >= MAX_GROEPEN_PER_LID:
                raise HTTPException(429, "Je zit al in veel groepen")
            g["leden"].append(user.id)
            _schrijf(d)
        return {"code": c, **_stand(d, user, w)}


@router.post("/bingo/samen/groep/{code}/verlaat")
def verlaat(code: str, week: str | None = None, user: User = Depends(require_user)):
    w = _week(week)
    c = _code(code)
    with _SLOT:
        d = _lees()
        g = d["groepen"].get(c)
        if g and user.id in g["leden"]:
            g["leden"].remove(user.id)
            if not g["leden"]:
                d["groepen"].pop(c, None)
            elif g.get("eigenaar") == user.id:
                g["eigenaar"] = g["leden"][0]
            _schrijf(d)
        return _stand(d, user, w)
