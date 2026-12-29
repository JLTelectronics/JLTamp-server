"""TMDb (themoviedb.org): titel, jaar, samenvatting, poster en cast bij een film.

Alleen urllib, net als deezer.py. Werkt met beide soorten sleutels: de korte
v3-"API key" (gaat als ?api_key=) en het lange v4-leestoken (eyJ..., gaat als
Bearer-header). De sleutel komt uit Beheer (meta "tmdb-sleutel") of uit de
omgeving (TMDB_API_KEY). Zonder sleutel doet dit niets en houdt een film de
titel en het jaar uit de bestandsnaam.

Taal: Nederlands eerst; een lege samenvatting valt terug op het Engels, want
voor kleinere films is er vaak geen Nederlandse tekst.
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import config
from .instellingen import _meta

log = logging.getLogger("jltamp.tmdb")

API = "https://api.themoviedb.org/3"
IMG = "https://image.tmdb.org/t/p"
TAAL = "nl-NL"

# TMDb staat ~50 verzoeken per seconde toe; een eerste scan van een grote
# verzameling doet er per film twee à drie. Ruim eronder blijven.
_rem = threading.Lock()
_laatste = [0.0]
_TUSSENPOZE = 0.06


def sleutel() -> str:
    return (_meta("tmdb-sleutel") or config.TMDB_API_KEY or "").strip()


def actief() -> bool:
    return bool(sleutel())


def _get(pad: str, **params) -> dict | None:
    key = sleutel()
    if not key:
        return None
    headers = {"Accept": "application/json", "User-Agent": "JLTamp/1.0"}
    if key.startswith("eyJ"):
        headers["Authorization"] = f"Bearer {key}"
    else:
        params["api_key"] = key
    url = f"{API}{pad}?{urllib.parse.urlencode(params)}"
    with _rem:
        wacht = _laatste[0] + _TUSSENPOZE - time.time()
        if wacht > 0:
            time.sleep(wacht)
        _laatste[0] = time.time()
    for poging in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                        timeout=15) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 429 and poging < 2:
                time.sleep(2 + poging * 2)
                continue
            if e.code in (401, 404):
                if e.code == 401:
                    log.warning("TMDb weigert de sleutel (401)")
                return None
            log.warning("TMDb %s: HTTP %s", pad, e.code)
            return None
        except Exception as e:  # netwerk weg, time-out
            log.warning("TMDb %s: %s", pad, e)
            time.sleep(1)
    return None


def zoek(titel: str, jaar: int | None = None) -> list[dict]:
    """Kandidaten, beste eerst (TMDb's eigen volgorde)."""
    params = {"query": titel, "language": TAAL, "include_adult": "false"}
    if jaar:
        params["year"] = str(jaar)
    data = _get("/search/movie", **params)
    res = (data or {}).get("results") or []
    if not res and jaar:
        # Het jaar in de bestandsnaam is soms dat van de release, niet van de
        # première: zonder jaar nog eens, en dan het dichtstbijzijnde nemen.
        data = _get("/search/movie", query=titel, language=TAAL, include_adult="false")
        res = (data or {}).get("results") or []
        def afstand(r):
            try:
                return abs(int((r.get("release_date") or "0")[:4]) - jaar)
            except ValueError:
                return 99
        res = sorted(res, key=afstand)
    return res


def kandidaten(titel: str, jaar: int | None = None) -> list[dict]:
    """Voor het koppelscherm in Beheer: compact."""
    uit = []
    for r in zoek(titel, jaar)[:12]:
        uit.append({
            "tmdbId": r.get("id"),
            "title": r.get("title") or r.get("original_title") or "",
            "year": int((r.get("release_date") or "0")[:4] or 0),
            "summary": r.get("overview") or "",
            "poster": f"{IMG}/w185{r['poster_path']}" if r.get("poster_path") else "",
        })
    return uit


def details(tmdb_id: int) -> dict | None:
    """Alles wat we bewaren, in onze eigen vorm."""
    d = _get(f"/movie/{tmdb_id}", language=TAAL,
             append_to_response="credits,release_dates")
    if not d:
        return None
    samenvatting = d.get("overview") or ""
    tagline = d.get("tagline") or ""
    if not samenvatting:
        en = _get(f"/movie/{tmdb_id}", language="en-US") or {}
        samenvatting = en.get("overview") or ""
        tagline = tagline or en.get("tagline") or ""
    credits = d.get("credits") or {}
    cast = [{
        "name": c.get("name") or "",
        "role": c.get("character") or "",
        "photo": f"{IMG}/w185{c['profile_path']}" if c.get("profile_path") else "",
    } for c in (credits.get("cast") or [])[:20]]
    regie = ", ".join(c.get("name") or "" for c in (credits.get("crew") or [])
                      if c.get("job") == "Director")
    keur = ""
    for land in (d.get("release_dates") or {}).get("results") or []:
        if land.get("iso_3166_1") == "NL":
            for rel in land.get("release_dates") or []:
                if rel.get("certification"):
                    keur = rel["certification"]
                    break
    try:
        jaar = int((d.get("release_date") or "0")[:4] or 0)
    except ValueError:
        jaar = 0
    return {
        "tmdb_id": int(d.get("id") or tmdb_id),
        "title": d.get("title") or "",
        "original_title": d.get("original_title") or "",
        "year": jaar,
        "summary": samenvatting,
        "tagline": tagline,
        "genres": [g.get("name") for g in d.get("genres") or [] if g.get("name")],
        "cast": cast,
        "director": regie,
        "rating": float(d.get("vote_average") or 0.0),
        "content_rating": keur,
        "runtime_min": int(d.get("runtime") or 0),
        "poster": d.get("poster_path") or "",
        "backdrop": d.get("backdrop_path") or "",
    }


def bewaar_plaatje(tmdb_pad: str, maat: str, doel: Path) -> str:
    """Download een TMDb-plaatje naar DATA_DIR; geeft het pad of "" terug."""
    if not tmdb_pad:
        return ""
    try:
        doel.parent.mkdir(parents=True, exist_ok=True)
        req = urllib.request.Request(f"{IMG}/{maat}{tmdb_pad}",
                                     headers={"User-Agent": "JLTamp/1.0"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
        if len(data) < 500:
            return ""
        tmp = doel.with_suffix(".part")
        tmp.write_bytes(data)
        tmp.replace(doel)
        return str(doel)
    except Exception as e:
        log.warning("plaatje %s niet opgehaald: %s", tmdb_pad, e)
        return ""


# ── series ───────────────────────────────────────────────────────────────────
def zoek_tv(titel: str, jaar: int | None = None) -> list[dict]:
    params = {"query": titel, "language": TAAL, "include_adult": "false"}
    if jaar:
        params["first_air_date_year"] = str(jaar)
    res = ((_get("/search/tv", **params) or {}).get("results")) or []
    if not res and jaar:
        res = ((_get("/search/tv", query=titel, language=TAAL, include_adult="false") or {})
               .get("results")) or []
    return res


def tv_details(tmdb_id: int) -> dict | None:
    """Een serie in onze eigen vorm (zelfde velden als details())."""
    d = _get(f"/tv/{tmdb_id}", language=TAAL, append_to_response="aggregate_credits,content_ratings")
    if not d:
        return None
    samenvatting = d.get("overview") or ""
    if not samenvatting:
        samenvatting = (_get(f"/tv/{tmdb_id}", language="en-US") or {}).get("overview") or ""
    cast = [{
        "name": c.get("name") or "",
        "role": ((c.get("roles") or [{}])[0].get("character") or ""),
        "photo": f"{IMG}/w185{c['profile_path']}" if c.get("profile_path") else "",
    } for c in ((d.get("aggregate_credits") or {}).get("cast") or [])[:20]]
    keur = ""
    for land in (d.get("content_ratings") or {}).get("results") or []:
        if land.get("iso_3166_1") == "NL" and land.get("rating"):
            keur = land["rating"]
    try:
        jaar = int((d.get("first_air_date") or "0")[:4] or 0)
    except ValueError:
        jaar = 0
    return {
        "tmdb_id": int(d.get("id") or tmdb_id),
        "title": d.get("name") or "",
        "original_title": d.get("original_name") or "",
        "year": jaar,
        "summary": samenvatting,
        "genres": [g.get("name") for g in d.get("genres") or [] if g.get("name")],
        "cast": cast,
        "creators": ", ".join(c.get("name") or "" for c in d.get("created_by") or []),
        "rating": float(d.get("vote_average") or 0.0),
        "content_rating": keur,
        "poster": d.get("poster_path") or "",
        "backdrop": d.get("backdrop_path") or "",
    }


def seizoen(tmdb_id: int, nummer: int) -> dict[int, dict]:
    """Afleveringen van één seizoen: nummer → {title, summary, still}."""
    d = _get(f"/tv/{tmdb_id}/season/{nummer}", language=TAAL) or {}
    en = None
    uit = {}
    for a in d.get("episodes") or []:
        samenvatting = a.get("overview") or ""
        if not samenvatting:
            if en is None:
                en = {e.get("episode_number"): e for e in
                      ((_get(f"/tv/{tmdb_id}/season/{nummer}", language="en-US") or {}).get("episodes") or [])}
            samenvatting = (en.get(a.get("episode_number")) or {}).get("overview") or ""
        uit[int(a.get("episode_number") or 0)] = {
            "title": a.get("name") or "",
            "summary": samenvatting,
            "still": a.get("still_path") or "",
        }
    return uit
