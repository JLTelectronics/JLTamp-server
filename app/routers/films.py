"""Films: bladeren, details, kijkvoortgang en afspelen — "Plex voor films".

Afspelen kent drie standen, gekozen per film en per soort apparaat (play()):

  direct     het bestand zoals het is, met Range (zoeken kost niets);
  remux      video gekopieerd, alleen het geluid omgezet naar AAC, als HLS —
             bijna gratis, voor bv. MKV met H.264 + AC3/DTS in een browser;
  transcode  alles omgezet naar H.264/AAC (max 1080p) als HLS — duur, dus
             begrensd op config.MAX_VIDEO_TRANSCODES tegelijk.

Een HLS-sessie begint op een tijdstip (`start`) en loopt vanaf daar vooruit,
zoals bij Plex. De speler telt `start` op bij zijn eigen tijd; wie verder
springt dan er al omgezet is, vraagt een nieuwe sessie op dat punt. Zo blijft
het ffmpeg-commando eenvoudig en hoeven segmentgrenzen nergens te kloppen met
een vooraf verzonnen playlist.

De sessie-id is lang en willekeurig en dient als sleutel voor de playlist en
de segmenten: native spelers (AVPlayer, ExoPlayer) sturen bij die verzoeken
geen headers mee, en een token in elke segment-URL zou in logs belanden.

Ondertitels gaan als WebVTT met absolute tijden; de app tekent ze zelf, zodat
ze ook kloppen in een sessie die halverwege begon.

Alleen-lezen op VIDEO_DIR. Omzettingen landen in DATA_DIR/cache/hls en worden
opgeruimd zodra een sessie een poos niets meer gevraagd heeft.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse, Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import func, select

from .. import config, tmdb
from ..db import SessionLocal
from ..deps import accessible_library_ids, require_admin, require_user
from ..instellingen import _meta, zet_meta
from ..models import (FilmProfiel, Library, Movie, Show, User, UserMovieList, UserMovieState,
                      UserShowList)

router = APIRouter()
log = logging.getLogger("jltamp.films")

HLS_DIR = config.CACHE_DIR / "hls"
SUB_CACHE = config.CACHE_DIR / "subs"
SEG_SEC = 6
# Zo ver mag ffmpeg vooruitlopen op wat de speler vraagt; daarna pauzeert hij
# (SIGSTOP). Scheelt CPU en schijf als iemand pauze drukt of stopt.
VOORSPRONG_SEG = 40          # ≈ 4 minuten
SESSIE_STIL_SEC = 120        # zo lang niets gevraagd → sessie weg
GEZIEN_VANAF = 0.92          # voorbij 92% telt als gezien


# ── toegang ──────────────────────────────────────────────────────────────────
class Kijker:
    """Wie er kijkt: de gebruiker plus het gekozen profiel ("Wie kijkt er?").

    `id` is de kijker-sleutel waaronder voortgang en Mijn lijst staan (zie
    models.FilmProfiel): het hoofdprofiel = user.id, een ander profiel
    = -profiel.id. `echt` is de gebruiker zelf, voor toegang tot bibliotheken.
    """

    def __init__(self, user: User, profiel: FilmProfiel | None):
        self.echt = user
        self.profiel = profiel
        self.id = _kijker_sleutel(user, profiel)
        self.is_admin = user.is_admin
        self.kind = bool(profiel and profiel.kind)


def _kijker_sleutel(user: User, p: FilmProfiel | None) -> int:
    return user.id if (p is None or p.hoofd) else -p.id


def _pin_sleutel(p: FilmProfiel) -> str:
    """Bewijs dat de pincode ingetikt is; verandert mee met de pincode."""
    return hashlib.sha256(f"{p.pin_hash}:{p.user_id}:{p.id}".encode()).hexdigest()[:24]


def _pin_hash(zout: str, pin: str) -> str:
    return hashlib.sha256(f"{zout}:{pin}".encode()).hexdigest()


def _hoofdprofiel(db, user: User) -> FilmProfiel:
    p = db.execute(select(FilmProfiel).where(
        FilmProfiel.user_id == user.id, FilmProfiel.hoofd.is_(True))).scalars().first()
    if not p:
        p = FilmProfiel(user_id=user.id, naam=(user.display_name or (user.email or "").split("@")[0] or "Ik")[:20],
                        hoofd=True, kleur="#e50914", avatar="🙂", aangemaakt=int(time.time()))
        db.add(p)
        db.commit()
    return p


def require_kijker(request: Request) -> Kijker:
    """De gebruiker plus het profiel uit X-Kijkprofiel ("id" of "id.sleutel"
    bij een pincode). Zonder kop: het hoofdprofiel (oudere apps)."""
    user = require_user(request)
    ruw = (request.headers.get("X-Kijkprofiel") or "").strip()
    db = SessionLocal()
    try:
        if ruw:
            pid, _, sleutel = ruw.partition(".")
            p = db.get(FilmProfiel, int(pid)) if pid.isdigit() else None
            if not p or p.user_id != user.id:
                raise HTTPException(409, "Profiel bestaat niet meer")
        else:
            p, sleutel = _hoofdprofiel(db, user), ""
        if p.pin_hash and not hmac.compare_digest(sleutel, _pin_sleutel(p)):
            raise HTTPException(423, "Profiel is vergrendeld")
        db.expunge(p)
        return Kijker(user, p)
    finally:
        db.close()


# Kinderprofiel: alleen wat duidelijk voor kinderen is. Op leeftijdskeuring
# (TMDb), op genre, of omdat het in een map Kids/Kinderen staat.
_KIND_KEURING = ("AL", "6", "G", "PG", "TV-Y", "TV-Y7", "TV-G", "TV-PG", "U", "0")
_KIND_GENRES = ("Animatie", "Animation", "Familie", "Family", "Kids", "Kinderen")


def _kind_ok(model):
    """SQL-voorwaarde: kindvriendelijk (Movie of Show)."""
    v = model.content_rating.in_(_KIND_KEURING)
    for g in _KIND_GENRES:
        v = v | model.genres.like(f'%"{g}"%')
    for map_ in ("Kids", "Kinderen", "kids", "kinderen"):
        v = v | model.path.like(f"%/{map_}/%")
    return v


def _kind_films(sel, user):
    """Beperk een select(Movie) voor een kinderprofiel. Een aflevering mag als
    de serie mag."""
    if not getattr(user, "kind", False):
        return sel
    shows = select(Show.id).where(_kind_ok(Show))
    return sel.where(((Movie.show_id == 0) & _kind_ok(Movie)) | Movie.show_id.in_(shows))


def _film_libs(db, user: User) -> list[int]:
    allowed = accessible_library_ids(db, getattr(user, "echt", user))
    q = select(Library.id).where(Library.kind == "movies")
    ids = [i for (i,) in db.execute(q).all()]
    return ids if allowed is None else [i for i in ids if i in allowed]


def _film(db, user: User, movie_id: int) -> Movie:
    m = db.get(Movie, movie_id)
    if not m or m.library_id not in _film_libs(db, user):
        raise HTTPException(404, "Film niet gevonden")
    if getattr(user, "kind", False) and not db.execute(
            _kind_films(select(Movie.id).where(Movie.id == m.id), user)).first():
        raise HTTPException(403, "Niet voor kinderprofielen")
    return m


def _json(s: str, standaard):
    try:
        return json.loads(s or "")
    except Exception:
        return standaard


def _state(db, user_id: int, movie_id: int) -> UserMovieState | None:
    return db.execute(select(UserMovieState).where(
        UserMovieState.user_id == user_id, UserMovieState.movie_id == movie_id)).scalar_one_or_none()


def _kwaliteit(m: Movie) -> str:
    h, w = m.height or 0, m.width or 0
    if w >= 3200 or h >= 1800:
        return "4K"
    if w >= 1800 or h >= 1000:
        return "1080p"
    if w >= 1200 or h >= 700:
        return "720p"
    return "SD" if h else ""


def _kort(m: Movie, st: UserMovieState | None, lijst: set[int] | None = None) -> dict:
    return {
        "id": m.id,
        "title": m.title,
        "year": m.year or None,
        "durationMs": m.duration_ms,
        "rating": round(m.rating, 1) if m.rating else None,
        "genres": _json(m.genres, []),
        "hasPoster": bool(m.poster_path),
        "hasBackdrop": bool(m.backdrop_path),
        "quality": _kwaliteit(m),
        "addedAt": m.added_at,
        "positionMs": st.position_ms if st else 0,
        "watched": bool(st.watched) if st else False,
        "inList": m.id in (lijst or ()),
        "libraryId": m.library_id,
        # Aflevering van een serie (0 = gewone film).
        "showId": m.show_id or 0,
        "season": m.season or 0,
        "episode": m.episode or 0,
        # Voor de grote kop en de kaarten (Netflix-stijl): een stukje tekst, en
        # of de browser het bestand stil kan voorvertonen zonder omzetten.
        "summary": (m.summary or "")[:320],
        "preview": _voorvertoning(m),
        "bitrateKbps": _bitrate_kbps(m),
    }


def _voorvertoning(m: Movie) -> bool:
    """Kan een browser dit bestand zo afspelen (beeld; geluid staat uit)?"""
    kan = _KAN["web"]
    return (m.container in kan["containers"] and m.vcodec in kan["video"]
            and m.pix_fmt in ("", "yuv420p", "yuvj420p"))


def _mijn_lijst(db, user_id: int) -> set[int]:
    return set(db.execute(select(UserMovieList.movie_id).where(
        UserMovieList.user_id == user_id)).scalars())


def _states(db, user_id: int, ids: list[int]) -> dict[int, UserMovieState]:
    if not ids:
        return {}
    return {s.movie_id: s for s in db.execute(select(UserMovieState).where(
        UserMovieState.user_id == user_id, UserMovieState.movie_id.in_(ids))).scalars()}


# ── bladeren ─────────────────────────────────────────────────────────────────
@router.get("/films/libraries")
def film_bibliotheken(user: User = Depends(require_user)):
    """Welke filmbibliotheken je ziet. Leeg = de app verbergt Films."""
    db = SessionLocal()
    try:
        ids = _film_libs(db, user)
        libs = [db.get(Library, i) for i in ids]
        series = db.execute(select(func.count()).select_from(Show).where(
            Show.library_id.in_(ids))).scalar() if ids else 0
        return {"libraries": [{"id": l.id, "name": l.name, "count": l.track_count,
                               "lastScanAt": l.last_scan_at} for l in libs if l],
                "tmdb": tmdb.actief(), "shows": int(series or 0)}
    finally:
        db.close()


_SORT = {
    "title": (Movie.sort_title.asc(),),
    "added": (Movie.added_at.desc(), Movie.id.desc()),
    "year": (Movie.year.desc(), Movie.sort_title.asc()),
    "rating": (Movie.rating.desc(), Movie.sort_title.asc()),
    "duration": (Movie.duration_ms.desc(),),
}


@router.get("/films")
def films(user: Kijker = Depends(require_kijker), library: int = 0, sort: str = "title",
          genre: str = "", q: str = "", unwatched: bool = False, decade: int = 0,
          offset: int = 0, limit: int = 200):
    db = SessionLocal()
    try:
        libs = _film_libs(db, user)
        if library:
            libs = [l for l in libs if l == library]
        if not libs:
            return {"items": [], "total": 0, "offset": offset}
        sel = _kind_films(select(Movie).where(Movie.library_id.in_(libs), Movie.show_id == 0), user)
        if q.strip():
            pat = f"%{q.strip()}%"
            sel = sel.where((Movie.title.ilike(pat)) | (Movie.original_title.ilike(pat))
                            | (Movie.cast.ilike(pat)) | (Movie.director.ilike(pat)))
        if genre:
            # Genres staan als JSON-tekst; "Actie" mag niet "Actie & avontuur" pakken.
            sel = sel.where(Movie.genres.like(f'%{json.dumps(genre, ensure_ascii=False)}%'))
        if decade:
            sel = sel.where(Movie.year >= decade, Movie.year < decade + 10)
        if unwatched:
            gezien = select(UserMovieState.movie_id).where(
                UserMovieState.user_id == user.id, UserMovieState.watched.is_(True))
            sel = sel.where(Movie.id.not_in(gezien))
        total = db.execute(select(func.count()).select_from(sel.subquery())).scalar() or 0
        sel = sel.order_by(*_SORT.get(sort, _SORT["title"])).offset(max(0, offset)).limit(
            max(1, min(limit, 500)))
        rows = list(db.execute(sel).scalars())
        st = _states(db, user.id, [m.id for m in rows])
        lijst = _mijn_lijst(db, user.id)
        return {"items": [_kort(m, st.get(m.id), lijst) for m in rows], "total": total, "offset": offset}
    finally:
        db.close()


@router.get("/films/home")
def films_home(user: Kijker = Depends(require_kijker)):
    """Het Films-scherm in één keer: verder kijken, nieuw, en rijen per genre."""
    db = SessionLocal()
    try:
        libs = _film_libs(db, user)
        if not libs:
            return {"continue": [], "recent": [], "genres": [], "rows": [], "total": 0,
                    "myList": [], "top": []}
        verder_q = _kind_films(select(Movie, UserMovieState).join(
            UserMovieState, UserMovieState.movie_id == Movie.id).where(
            UserMovieState.user_id == user.id, UserMovieState.watched.is_(False),
            UserMovieState.position_ms > 10_000, Movie.library_id.in_(libs)).order_by(
            UserMovieState.updated_at.desc()).limit(40), user)
        lijst = _mijn_lijst(db, user.id)
        verder, al_serie = [], set()
        for m, s_ in db.execute(verder_q).all():
            if m.show_id:
                if m.show_id in al_serie:
                    continue  # per serie alleen de laatste aflevering
                al_serie.add(m.show_id)
            verder.append(_met_serie(db, _kort(m, s_, lijst), m))
        # Series waar je een aflevering uitkeek: de volgende staat klaar.
        for sh_id, volgende in _volgende_afleveringen(db, user, libs, al_serie):
            verder.append(volgende)
        verder = verder[:20]

        # Mijn lijst, nieuwste eerst.
        mijn = list(db.execute(_kind_films(select(Movie).join(
            UserMovieList, UserMovieList.movie_id == Movie.id).where(
            UserMovieList.user_id == user.id, Movie.library_id.in_(libs)).order_by(
            UserMovieList.added_at.desc()), user)).scalars())

        # Top 10 van deze server: hoe vaak gekeken (door iedereen), dan hoeveel
        # mensen eraan begonnen, dan waardering en nieuw. Zo staat er ook iets
        # zolang er nog niemand iets uitgekeken heeft.
        pop = dict(db.execute(select(
            UserMovieState.movie_id,
            func.sum(UserMovieState.view_count) * 3 + func.count(UserMovieState.id)).group_by(
            UserMovieState.movie_id)).all())
        alle_m = list(db.execute(_kind_films(select(Movie).where(
            Movie.library_id.in_(libs), Movie.show_id == 0), user)).scalars())
        top_rows = sorted(alle_m, key=lambda m: (-(pop.get(m.id) or 0), -(m.rating or 0),
                                                 -(m.added_at or 0)))[:10]

        recent_rows = list(db.execute(_kind_films(select(Movie).where(
            Movie.library_id.in_(libs), Movie.show_id == 0), user).order_by(
            Movie.added_at.desc(), Movie.id.desc()).limit(30)).scalars())

        alle = list(db.execute(_kind_films(select(Movie.id, Movie.genres).where(
            Movie.library_id.in_(libs), Movie.show_id == 0), user)).all())
        tel: dict[str, int] = {}
        for _, g in alle:
            for naam in _json(g, []):
                tel[naam] = tel.get(naam, 0) + 1
        genres = sorted(tel, key=lambda n: (-tel[n], n))

        rijen = []
        for naam in genres[:6]:
            if tel[naam] < 3:
                continue
            ms = list(db.execute(_kind_films(select(Movie).where(
                Movie.library_id.in_(libs), Movie.show_id == 0,
                Movie.genres.like(f'%{json.dumps(naam, ensure_ascii=False)}%')), user).order_by(
                Movie.rating.desc()).limit(25)).scalars())
            rijen.append({"genre": naam, "items": ms})

        ids = [m.id for m in recent_rows] + [m.id for r in rijen for m in r["items"]] \
            + [m.id for m in mijn] + [m.id for m in top_rows]
        st = _states(db, user.id, ids)
        return {
            "continue": verder,
            "myList": [_kort(m, st.get(m.id), lijst) for m in mijn],
            "top": [_kort(m, st.get(m.id), lijst) for m in top_rows] if len(alle_m) >= 3 else [],
            "recent": [_kort(m, st.get(m.id), lijst) for m in recent_rows],
            "genres": [{"name": n, "count": tel[n]} for n in genres],
            "rows": [{"genre": r["genre"], "items": [_kort(m, st.get(m.id), lijst) for m in r["items"]]}
                     for r in rijen],
            "total": len(alle),
        }
    finally:
        db.close()


def _taal_label(code: str) -> str:
    from ..video_scanner import _taalnaam
    return _taalnaam(code) if code else ""


# ── series ───────────────────────────────────────────────────────────────────
def _met_serie(db, d: dict, m: Movie) -> dict:
    """Een aflevering krijgt de naam van zijn serie erbij (voor kaarten en speler)."""
    if m.show_id:
        sh = db.get(Show, m.show_id)
        d["showTitle"] = sh.title if sh else ""
        d["showHasBackdrop"] = bool(sh and sh.backdrop_path)
        d["genres"] = _json(sh.genres, []) if sh else d.get("genres", [])
    return d


def _afleveringen(db, show_id: int) -> list[Movie]:
    return list(db.execute(select(Movie).where(Movie.show_id == show_id).order_by(
        Movie.season, Movie.episode, Movie.id)).scalars())


def _volgende(db, user: User, afl: list[Movie]) -> Movie | None:
    """Waar je verder gaat: de aflevering waar je in zit, anders die na de
    laatst gekeken, anders de eerste."""
    if not afl:
        return None
    st = _states(db, user.id, [a.id for a in afl])
    laatst = max((st[a.id] for a in afl if a.id in st), key=lambda x: x.updated_at or 0, default=None)
    if not laatst:
        return afl[0]
    i = next(i for i, a in enumerate(afl) if a.id == laatst.movie_id)
    if not laatst.watched and (laatst.position_ms or 0) > 0:
        return afl[i]
    return afl[i + 1] if i + 1 < len(afl) else None


def _volgende_afleveringen(db, user: User, libs: list[int], al: set[int]):
    """Series waarvan je de laatste aflevering uitkeek: de volgende, voor Verder kijken."""
    rijen = db.execute(_kind_films(select(Movie.show_id, func.max(UserMovieState.updated_at)).join(
        UserMovieState, UserMovieState.movie_id == Movie.id).where(
        UserMovieState.user_id == user.id, Movie.show_id > 0, Movie.library_id.in_(libs)), user).group_by(
        Movie.show_id).order_by(func.max(UserMovieState.updated_at).desc()).limit(20)).all()
    for sh_id, _ in rijen:
        if sh_id in al:
            continue
        v = _volgende(db, user, _afleveringen(db, sh_id))
        if v:
            yield sh_id, _met_serie(db, _kort(v, _state(db, user.id, v.id)), v)


def _serie_lijst(db, user_id: int) -> dict[int, int]:
    """show_id → added_at voor Mijn lijst."""
    return dict(db.execute(select(UserShowList.show_id, UserShowList.added_at).where(
        UserShowList.user_id == user_id)).all())


def _show_kort(db, user: User, sh: Show, afl: list[Movie] | None = None,
               lijst: dict[int, int] | None = None) -> dict:
    afl = afl if afl is not None else _afleveringen(db, sh.id)
    volg = _volgende(db, user, afl)
    lijst = lijst if lijst is not None else _serie_lijst(db, user.id)
    return {
        "inList": sh.id in lijst, "listAddedAt": lijst.get(sh.id, 0),
        "id": sh.id, "title": sh.title, "year": sh.year or None, "genres": _json(sh.genres, []),
        "summary": (sh.summary or "")[:320], "hasPoster": bool(sh.poster_path),
        "hasBackdrop": bool(sh.backdrop_path), "addedAt": sh.added_at,
        "seasons": len({a.season for a in afl}), "episodes": len(afl),
        "rating": round(sh.rating, 1) if sh.rating else None,
        "next": _met_serie(db, _kort(volg, _state(db, user.id, volg.id)), volg) if volg else None,
    }


def _show(db, user: User, show_id: int) -> Show:
    sh = db.get(Show, show_id)
    if not sh or sh.library_id not in _film_libs(db, user):
        raise HTTPException(404, "Serie niet gevonden")
    if getattr(user, "kind", False) and not db.execute(
            select(Show.id).where(Show.id == sh.id, _kind_ok(Show))).first():
        raise HTTPException(403, "Niet voor kinderprofielen")
    return sh


@router.get("/series")
def series_lijst(user: Kijker = Depends(require_kijker)):
    db = SessionLocal()
    try:
        libs = _film_libs(db, user)
        if not libs:
            return {"items": []}
        sel = select(Show).where(Show.library_id.in_(libs))
        if getattr(user, "kind", False):
            sel = sel.where(_kind_ok(Show))
        shows = list(db.execute(sel.order_by(Show.sort_title)).scalars())
        lijst = _serie_lijst(db, user.id)
        return {"items": [_show_kort(db, user, sh, lijst=lijst) for sh in shows]}
    finally:
        db.close()


@router.get("/series/{show_id}")
def serie(show_id: int, user: Kijker = Depends(require_kijker)):
    db = SessionLocal()
    try:
        sh = _show(db, user, show_id)
        afl = _afleveringen(db, sh.id)
        st = _states(db, user.id, [a.id for a in afl])
        uit = _show_kort(db, user, sh, afl)
        seizoenen: dict[int, list] = {}
        for a in afl:
            k = _kort(a, st.get(a.id))
            k["summary"] = a.summary or ""
            seizoenen.setdefault(a.season, []).append(k)
        uit.update({
            "summary": sh.summary, "cast": _json(sh.cast, []), "creators": sh.creators,
            "contentRating": sh.content_rating, "originalTitle": sh.original_title if sh.original_title != sh.title else "",
            "seasonsList": [{"season": n, "episodes": seizoenen[n]} for n in sorted(seizoenen)],
        })
        return uit
    finally:
        db.close()


class SerieLijstBody(BaseModel):
    inList: bool


@router.post("/series/{show_id}/list")
def serie_in_lijst(show_id: int, body: SerieLijstBody, user: Kijker = Depends(require_kijker)):
    db = SessionLocal()
    try:
        sh = _show(db, user, show_id)
        rij = db.execute(select(UserShowList).where(
            UserShowList.user_id == user.id, UserShowList.show_id == sh.id)).scalar_one_or_none()
        if body.inList and not rij:
            db.add(UserShowList(user_id=user.id, show_id=sh.id, added_at=int(time.time())))
        elif not body.inList and rij:
            db.delete(rij)
        db.commit()
        return {"inList": body.inList}
    finally:
        db.close()


@router.get("/series/{show_id}/{welk}")
def serie_plaatje(show_id: int, welk: str, user: User = Depends(require_user)):
    if welk not in ("poster", "backdrop"):
        raise HTTPException(404, "Onbekend")
    db = SessionLocal()
    try:
        sh = _show(db, user, show_id)
        pad = sh.poster_path if welk == "poster" else sh.backdrop_path
    finally:
        db.close()
    if not pad or not os.path.exists(pad):
        raise HTTPException(404, "Geen plaatje")
    return FileResponse(pad, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


_RUIS = os.urandom(64 * 1024)  # niet in te pakken: anders meet je de compressie


@router.get("/films/snelheid")
def snelheidstest(kb: int = 1024, user: User = Depends(require_user)):
    """Zoveel KB onsamendrukbare bytes, voor de speler om de verbinding te meten
    voordat hij een kwaliteit kiest. Nooit uit een cache (Cloudflare)."""
    blokken = max(1, min(kb, 8192) // 64)

    def stroom():
        for _ in range(blokken):
            yield _RUIS

    return StreamingResponse(stroom(), media_type="application/octet-stream", headers={
        "Cache-Control": "no-store, no-transform", "Content-Length": str(blokken * len(_RUIS))})


@router.get("/films/history")
def kijkgeschiedenis(user: Kijker = Depends(require_kijker), limit: int = 200):
    """Wat je gekeken hebt (of waar je aan begon), nieuwste eerst, met wanneer."""
    db = SessionLocal()
    try:
        libs = _film_libs(db, user)
        if not libs:
            return {"items": []}
        rijen = db.execute(_kind_films(select(Movie, UserMovieState).join(
            UserMovieState, UserMovieState.movie_id == Movie.id).where(
            UserMovieState.user_id == user.id, Movie.library_id.in_(libs),
            (UserMovieState.position_ms > 0) | (UserMovieState.watched.is_(True))
            | (UserMovieState.view_count > 0)), user).order_by(
            UserMovieState.updated_at.desc()).limit(max(1, min(limit, 1000)))).all()
        lijst = _mijn_lijst(db, user.id)
        return {"items": [{**_met_serie(db, _kort(m, st, lijst), m), "watchedAt": st.updated_at or 0,
                           "viewCount": st.view_count or 0} for m, st in rijen]}
    finally:
        db.close()


# ── profielen ("Wie kijkt er?") ──────────────────────────────────────────────
MAX_PROFIELEN = 5          # zoals Netflix


def _profiel_uit(p: FilmProfiel) -> dict:
    return {"id": p.id, "naam": p.naam, "kleur": p.kleur, "avatar": p.avatar,
            "kind": bool(p.kind), "hoofd": bool(p.hoofd), "pin": bool(p.pin_hash)}


def _beheerder(request: Request) -> User:
    """Profielen beheren mag niet vanuit een kinderprofiel (net als Netflix)."""
    user = require_user(request)
    if (request.headers.get("X-Kijkprofiel") or "").strip():
        k = require_kijker(request)
        if k.kind:
            raise HTTPException(403, "Niet vanuit een kinderprofiel")
    return user


class ProfielBody(BaseModel):
    naam: str | None = None
    kleur: str | None = None
    avatar: str | None = None
    kind: bool | None = None
    pin: str | None = None          # 4 cijfers; "" = pincode eraf
    huidigePin: str | None = None   # nodig om een vergrendeld profiel te wijzigen


def _zet_profiel(p: FilmProfiel, body: ProfielBody) -> None:
    if body.naam is not None:
        naam = body.naam.strip()[:20]
        if not naam:
            raise HTTPException(400, "Naam is leeg")
        p.naam = naam
    if body.kleur is not None and re.fullmatch(r"#[0-9a-fA-F]{6}", body.kleur):
        p.kleur = body.kleur
    if body.avatar is not None and 0 < len(body.avatar) <= 8:
        p.avatar = body.avatar
    if body.kind is not None:
        p.kind = bool(body.kind) and not p.hoofd   # het hoofdprofiel blijft volwassen
    if body.pin is not None:
        if body.pin == "":
            p.pin_hash, p.pin_zout = "", ""
        elif re.fullmatch(r"\d{4}", body.pin):
            p.pin_zout = secrets.token_hex(8)
            p.pin_hash = _pin_hash(p.pin_zout, body.pin)
        else:
            raise HTTPException(400, "Pincode is 4 cijfers")


def _mijn_profiel(db, user: User, profiel_id: int, body: ProfielBody | None = None) -> FilmProfiel:
    p = db.get(FilmProfiel, profiel_id)
    if not p or p.user_id != user.id:
        raise HTTPException(404, "Profiel niet gevonden")
    if p.pin_hash and (body is None or not body.huidigePin
                       or not hmac.compare_digest(_pin_hash(p.pin_zout, body.huidigePin), p.pin_hash)):
        raise HTTPException(423, "Pincode nodig")
    return p


@router.get("/films/profielen")
def profielen(user: User = Depends(require_user)):
    db = SessionLocal()
    try:
        _hoofdprofiel(db, user)
        rijen = db.execute(select(FilmProfiel).where(FilmProfiel.user_id == user.id).order_by(
            FilmProfiel.hoofd.desc(), FilmProfiel.id)).scalars()
        return {"items": [_profiel_uit(p) for p in rijen], "max": MAX_PROFIELEN}
    finally:
        db.close()


@router.post("/films/profielen")
def profiel_nieuw(body: ProfielBody, user: User = Depends(_beheerder)):
    db = SessionLocal()
    try:
        _hoofdprofiel(db, user)
        n = db.execute(select(func.count()).select_from(FilmProfiel).where(
            FilmProfiel.user_id == user.id)).scalar() or 0
        if n >= MAX_PROFIELEN:
            raise HTTPException(400, f"Maximaal {MAX_PROFIELEN} profielen")
        p = FilmProfiel(user_id=user.id, aangemaakt=int(time.time()))
        if not (body.naam or "").strip():
            raise HTTPException(400, "Naam is leeg")
        _zet_profiel(p, body)
        db.add(p)
        db.commit()
        return _profiel_uit(p)
    finally:
        db.close()


@router.put("/films/profielen/{profiel_id}")
def profiel_wijzig(profiel_id: int, body: ProfielBody, user: User = Depends(_beheerder)):
    db = SessionLocal()
    try:
        p = _mijn_profiel(db, user, profiel_id, body)
        _zet_profiel(p, body)
        db.commit()
        return _profiel_uit(p)
    finally:
        db.close()


@router.delete("/films/profielen/{profiel_id}")
def profiel_weg(profiel_id: int, request: Request, user: User = Depends(_beheerder),
                pin: str = ""):
    """Profiel weg, met zijn voortgang, Mijn lijst en geschiedenis. Het
    hoofdprofiel blijft (daar staat alles van vóór de profielen)."""
    db = SessionLocal()
    try:
        p = _mijn_profiel(db, user, profiel_id, ProfielBody(huidigePin=pin or None))
        if p.hoofd:
            raise HTTPException(400, "Het hoofdprofiel kan niet weg")
        sleutel = _kijker_sleutel(user, p)
        for tabel in (UserMovieState, UserMovieList, UserShowList):
            db.query(tabel).filter(tabel.user_id == sleutel).delete()
        db.delete(p)
        db.commit()
        return {"ok": True}
    finally:
        db.close()


class OpenBody(BaseModel):
    pin: str = ""


@router.post("/films/profielen/{profiel_id}/open")
def profiel_open(profiel_id: int, body: OpenBody, user: User = Depends(require_user)):
    """Kiezen in "Wie kijkt er?". Geeft de waarde voor X-Kijkprofiel; bij een
    pincode alleen met de goede pincode."""
    db = SessionLocal()
    try:
        p = db.get(FilmProfiel, profiel_id)
        if not p or p.user_id != user.id:
            raise HTTPException(404, "Profiel niet gevonden")
        if p.pin_hash:
            if not hmac.compare_digest(_pin_hash(p.pin_zout, body.pin or ""), p.pin_hash):
                time.sleep(0.5)  # raden traag maken
                raise HTTPException(403, "Verkeerde pincode")
            return {"sleutel": f"{p.id}.{_pin_sleutel(p)}", "profiel": _profiel_uit(p)}
        return {"sleutel": str(p.id), "profiel": _profiel_uit(p)}
    finally:
        db.close()


@router.get("/films/{movie_id}")
def film(movie_id: int, user: Kijker = Depends(require_kijker)):
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        st = _state(db, user.id, m.id)
        uit = _met_serie(db, _kort(m, st, _mijn_lijst(db, user.id)), m)
        if m.show_id:
            volg = db.execute(select(Movie).where(
                Movie.show_id == m.show_id,
                (Movie.season > m.season) | ((Movie.season == m.season) & (Movie.episode > m.episode))).order_by(
                Movie.season, Movie.episode).limit(1)).scalar_one_or_none()
            uit["next"] = _met_serie(db, _kort(volg, _state(db, user.id, volg.id)), volg) if volg else None
        subs = []
        for i, s in enumerate(_json(m.subtitles, [])):
            if not s.get("text"):
                continue  # beeld-ondertitels (PGS/VobSub) kunnen we niet tonen
            label = _taal_label(s.get("language", "")) or s.get("title") or f"Ondertitel {i + 1}"
            if s.get("forced"):
                label += " (geforceerd)"
            subs.append({"id": i, "label": label, "language": s.get("language", ""),
                         "forced": bool(s.get("forced"))})
        audio = []
        for a in _json(m.audio_tracks, []):
            kan = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(a.get("channels"), "")
            label = " · ".join(x for x in (_taal_label(a.get("language", "")) or a.get("title"),
                                           (a.get("codec") or "").upper(), kan) if x)
            audio.append({"id": a.get("index", 0), "label": label or f"Spoor {a.get('index', 0) + 1}",
                          "language": a.get("language", ""), "default": bool(a.get("default"))})
        uit.update({
            "originalTitle": m.original_title if m.original_title != m.title else "",
            "summary": m.summary,
            "tagline": m.tagline,
            "director": m.director,
            "cast": _json(m.cast, []),
            "contentRating": m.content_rating,
            "tmdbId": m.tmdb_id or None,
            "video": {"codec": m.vcodec, "width": m.width, "height": m.height,
                      "container": m.container},
            "audioTracks": audio,
            "subtitles": subs,
            "fileName": Path(m.path).name if user.is_admin else "",
            "sizeBytes": m.size,
            # Gemiddelde bitrate van het bestand: de speler kiest daarmee "Auto".
            "bitrateKbps": _bitrate_kbps(m),
        })
        return uit
    finally:
        db.close()


def _plaatje(movie_id: int, user: User, welk: str):
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        pad = m.poster_path if welk == "poster" else m.backdrop_path
    finally:
        db.close()
    if not pad or not os.path.exists(pad):
        raise HTTPException(404, "Geen plaatje")
    ext = Path(pad).suffix.lower()
    mt = {".png": "image/png", ".webp": "image/webp"}.get(ext, "image/jpeg")
    return FileResponse(pad, media_type=mt, headers={"Cache-Control": "private, max-age=86400"})


@router.get("/films/{movie_id}/poster")
def poster(movie_id: int, user: User = Depends(require_user)):
    return _plaatje(movie_id, user, "poster")


@router.get("/films/{movie_id}/backdrop")
def backdrop(movie_id: int, user: User = Depends(require_user)):
    return _plaatje(movie_id, user, "backdrop")


# ── kijkvoortgang ────────────────────────────────────────────────────────────
class VoortgangBody(BaseModel):
    position_ms: int
    duration_ms: int = 0


@router.post("/films/{movie_id}/progress")
def voortgang(movie_id: int, body: VoortgangBody, user: Kijker = Depends(require_kijker)):
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        st = _state(db, user.id, m.id)
        if not st:
            st = UserMovieState(user_id=user.id, movie_id=m.id)
            db.add(st)
        duur = m.duration_ms or body.duration_ms
        pos = max(0, body.position_ms)
        if duur and pos >= duur * GEZIEN_VANAF:
            if not st.watched:
                st.view_count = (st.view_count or 0) + 1
            st.watched, st.position_ms = True, 0
        else:
            st.position_ms = pos
            if pos > 60_000:
                st.watched = False  # opnieuw aan het kijken
        st.updated_at = int(time.time())
        db.commit()
        return {"positionMs": st.position_ms, "watched": st.watched}
    finally:
        db.close()


class GezienBody(BaseModel):
    watched: bool


@router.post("/films/{movie_id}/watched")
def gezien(movie_id: int, body: GezienBody, user: Kijker = Depends(require_kijker)):
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        st = _state(db, user.id, m.id)
        if not st:
            st = UserMovieState(user_id=user.id, movie_id=m.id)
            db.add(st)
        if body.watched and not st.watched:
            st.view_count = (st.view_count or 0) + 1
        st.watched, st.position_ms, st.updated_at = body.watched, 0, int(time.time())
        db.commit()
        return {"watched": st.watched}
    finally:
        db.close()


@router.delete("/films/{movie_id}/history")
def uit_geschiedenis(movie_id: int, user: Kijker = Depends(require_kijker)):
    """Uit je kijkgeschiedenis halen, zoals bij Netflix: ook uit Verder kijken."""
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        db.query(UserMovieState).filter(UserMovieState.user_id == user.id,
                                        UserMovieState.movie_id == m.id).delete()
        db.commit()
        return {"ok": True}
    finally:
        db.close()


class LijstBody(BaseModel):
    inList: bool


@router.post("/films/{movie_id}/list")
def mijn_lijst(movie_id: int, body: LijstBody, user: Kijker = Depends(require_kijker)):
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        rij = db.execute(select(UserMovieList).where(
            UserMovieList.user_id == user.id, UserMovieList.movie_id == m.id)).scalar_one_or_none()
        if body.inList and not rij:
            db.add(UserMovieList(user_id=user.id, movie_id=m.id, added_at=int(time.time())))
        elif not body.inList and rij:
            db.delete(rij)
        db.commit()
        return {"inList": body.inList}
    finally:
        db.close()


# ── voorvertoningsbeeldjes boven de tijdbalk (zoals Netflix) ─────────────────
# Eén beeldje per TRICK_SEC seconden, 10×10 per vel. Alleen keyframes
# decoderen (-skip_frame nokey): een film van twee uur kost dan een minuut of
# twee, niet een kwartier. Gemaakt op het eerste verzoek, op de achtergrond.
TRICK_DIR = config.DATA_DIR / "cache" / "trick"
TRICK_SEC, TRICK_B, TRICK_TEGELS = 10, 240, 10
_trick_bezig: set[int] = set()
_trick_slot = threading.Lock()


def _trick_maken(movie_id: int, pad: str, breedte: int, hoogte: int) -> None:
    doel = TRICK_DIR / str(movie_id)
    tijdelijk = TRICK_DIR / f"{movie_id}.deel"
    try:
        shutil.rmtree(tijdelijk, ignore_errors=True)
        tijdelijk.mkdir(parents=True, exist_ok=True)
        h = max(2, int(round(TRICK_B * (hoogte or 9) / (breedte or 16) / 2)) * 2)
        subprocess.run(
            ["nice", "-n", "15", "ffmpeg", "-nostdin", "-v", "error", "-skip_frame", "nokey",
             "-i", pad, "-an", "-sn", "-vf",
             f"fps=1/{TRICK_SEC},scale={TRICK_B}:{h},tile={TRICK_TEGELS}x{TRICK_TEGELS}",
             "-q:v", "5", str(tijdelijk / "v%03d.jpg")],
            timeout=1800, check=True, capture_output=True)
        vellen = len(list(tijdelijk.glob("v*.jpg")))
        (tijdelijk / "info.json").write_text(json.dumps(
            {"interval": TRICK_SEC, "w": TRICK_B, "h": h, "tiles": TRICK_TEGELS, "sheets": vellen}))
        shutil.rmtree(doel, ignore_errors=True)
        tijdelijk.rename(doel)
    except Exception as e:
        log.info("geen voorvertoningsbeeldjes voor film %s: %s", movie_id, e)
        shutil.rmtree(tijdelijk, ignore_errors=True)
    finally:
        with _trick_slot:
            _trick_bezig.discard(movie_id)


@router.get("/films/{movie_id}/trick")
def trick_info(movie_id: int, user: User = Depends(require_user)):
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        pad, b, h = m.path, m.width, m.height
    finally:
        db.close()
    info = TRICK_DIR / str(movie_id) / "info.json"
    if info.exists():
        return {"ready": True, **json.loads(info.read_text())}
    with _trick_slot:
        # Eén tegelijk: het is een extraatje, de server heeft belangrijker werk.
        if movie_id not in _trick_bezig and not _trick_bezig and os.path.exists(pad):
            _trick_bezig.add(movie_id)
            threading.Thread(target=_trick_maken, args=(movie_id, pad, b, h), daemon=True).start()
    return {"ready": False}


@router.get("/films/{movie_id}/trick/{vel}.jpg")
def trick_vel(movie_id: int, vel: int, user: User = Depends(require_user)):
    db = SessionLocal()
    try:
        _film(db, user, movie_id)
    finally:
        db.close()
    pad = TRICK_DIR / str(movie_id) / f"v{max(1, vel):03d}.jpg"
    if not pad.exists():
        raise HTTPException(404, "Nog niet klaar")
    return FileResponse(pad, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=604800"})


# ── ondertitels ──────────────────────────────────────────────────────────────
_SRT_TIJD = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)")


def _naar_vtt(tekst: str) -> str:
    """SRT → WebVTT (komma's in de tijden, kop erboven). Al VTT: zo laten."""
    tekst = tekst.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    if tekst.startswith("WEBVTT"):
        return tekst
    regels = []
    for regel in tekst.split("\n"):
        if "-->" in regel:
            regel = _SRT_TIJD.sub(lambda m: f"{int(m[1]):02d}:{m[2]}:{m[3]}.{m[4][:3]:0<3}", regel)
        regels.append(regel)
    return "WEBVTT\n\n" + "\n".join(regels)


def _lees_tekst(pad: Path) -> str:
    data = pad.read_bytes()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


@router.get("/films/{movie_id}/subtitles/{sub_id}.vtt")
def ondertitel(movie_id: int, sub_id: int, user: User = Depends(require_user)):
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        subs = _json(m.subtitles, [])
        pad, mtime = m.path, m.mtime
    finally:
        db.close()
    if sub_id < 0 or sub_id >= len(subs) or not subs[sub_id].get("text"):
        raise HTTPException(404, "Ondertitel niet gevonden")
    s = subs[sub_id]
    if s["kind"] == "file":
        bestand = Path(pad).parent / s["file"]
        if not bestand.exists():
            raise HTTPException(404, "Ondertitelbestand weg")
        return PlainTextResponse(_naar_vtt(_lees_tekst(bestand)), media_type="text/vtt")
    # Ingebakken: één keer uitpakken (leest het hele bestand) en bewaren.
    SUB_CACHE.mkdir(parents=True, exist_ok=True)
    cache = SUB_CACHE / f"{movie_id}-{sub_id}-{mtime}.vtt"
    if not cache.exists():
        tmp = cache.with_suffix(".part")
        r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", pad,
                            "-map", f"0:s:{s['index']}", "-f", "webvtt", "-y", str(tmp)],
                           capture_output=True, timeout=600)
        if r.returncode != 0 or not tmp.exists():
            tmp.unlink(missing_ok=True)
            raise HTTPException(500, "Ondertitel uitpakken mislukt")
        tmp.replace(cache)
    return FileResponse(cache, media_type="text/vtt")


# ── afspelen: de keuze ───────────────────────────────────────────────────────
_MT = {"mp4": "video/mp4", "mov": "video/mp4", "m4v": "video/mp4", "webm": "video/webm",
       "matroska": "video/x-matroska", "mkv": "video/x-matroska"}

# Wat elk soort apparaat zelf kan. Bewust krap: liever een keer onnodig remuxen
# (kost niets) dan een zwart scherm.
_KAN = {
    "web": {"containers": {"mov", "mp4", "webm"}, "video": {"h264", "vp9", "av1"},
            "audio": {"aac", "mp3", "opus", "vorbis", "flac"}},
    "ios": {"containers": {"mov", "mp4"}, "video": {"h264", "hevc"},
            "audio": {"aac", "mp3", "ac3", "eac3", "alac", "flac"}},
    "android": {"containers": {"mov", "mp4", "matroska", "webm"},
                "video": {"h264", "hevc", "vp9", "av1"},
                "audio": {"aac", "mp3", "ac3", "eac3", "opus", "vorbis", "flac"}},
}


# Kwaliteitsstanden, zoals Plex: omzetten met een plafond op de bitrate, zodat
# het ook over een smalle verbinding (thuis-upload + Cloudflare, ~18 Mbit/s
# gemeten) vloeiend blijft. "orig" = het bestand zelf (direct of remux) waar het
# kan. Hoogte, maxrate, bufsize, geluid.
NIVEAUS = {
    "1080": (1080, "8M", "12M", "192k"),
    "720": (720, "4M", "6M", "160k"),
    "480": (480, "1500k", "2500k", "128k"),
}
_PLAFOND_KBPS = {"1080": 8000, "720": 4000, "480": 1500}


def _bitrate_kbps(m: Movie) -> int:
    return int(m.size * 8 / m.duration_ms) if m.size and m.duration_ms else 0


def _niveau_nodig(m: Movie, q: str) -> bool:
    """Moet er voor niveau q echt omgezet worden? Niet als het bestand al
    kleiner en lager is: dan is het origineel beter én goedkoper."""
    if q not in NIVEAUS:
        return False
    hoogte = NIVEAUS[q][0]
    return not ((m.height or 0) <= hoogte and 0 < _bitrate_kbps(m) <= _PLAFOND_KBPS[q] * 1.1)


def _stand(m: Movie, client: str, audio: int) -> str:
    kan = _KAN.get(client, _KAN["web"])
    acht_bit = m.pix_fmt in ("", "yuv420p", "yuvj420p")
    gewone_video = m.vcodec in kan["video"] and (m.vcodec != "h264" or acht_bit)
    sporen = _json(m.audio_tracks, [])
    spoor = next((a for a in sporen if a.get("index") == audio), sporen[0] if sporen else None)
    geluid_ok = spoor is None or spoor.get("codec") in kan["audio"]
    if m.container in kan["containers"] and gewone_video and geluid_ok and audio in (0, -1):
        return "direct"
    # Video kopiëren in HLS/MPEG-TS kan alleen met H.264 (8 bit).
    if m.vcodec == "h264" and acht_bit:
        return "remux"
    return "transcode"


@router.get("/films/{movie_id}/play")
def afspelen(movie_id: int, request: Request, user: Kijker = Depends(require_kijker),
             client: str = "web", start_ms: int = 0, audio: int = 0, force: str = "",
             q: str = ""):
    """Vertelt de speler wat hij moet laden. `force` = direct|remux|transcode
    (als direct toch niet ging). `q` = 1080|720|480: omzetten met een plafond op
    de bitrate (voor een trage verbinding); leeg of "orig" = het origineel."""
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        niveau = q if _niveau_nodig(m, q) else ""
        if niveau:
            stand = "transcode"
        else:
            stand = force if force in ("direct", "remux", "transcode") else _stand(m, client, audio)
        if stand == "remux" and m.vcodec != "h264":
            stand = "transcode"
        info = {"id": m.id, "path": m.path, "duration_ms": m.duration_ms, "vcodec": m.vcodec,
                "height": m.height, "container": m.container, "niveau": niveau}
    finally:
        db.close()
    if stand == "direct":
        ext = Path(info["path"]).suffix.lower().lstrip(".")
        return {"mode": "direct", "url": f"/films/{movie_id}/file", "startMs": 0,
                "offsetMs": 0, "durationMs": info["duration_ms"], "quality": "orig",
                "mimeType": _MT.get(ext) or _MT.get(info["container"], "video/mp4")}
    # Een gebruiker kijkt één ding tegelijk: zijn vorige sessie van dezelfde
    # film (vorige zoekpositie) ruimen we meteen op.
    _stop_sessies(lambda s: s["user_id"] == user.id and s["movie_id"] == movie_id)
    sid = _start_sessie(user.id, info, stand, max(0, start_ms), audio)
    begin = _wacht_op_begin(_sessies[sid])
    if begin is None:
        _stop_sessies(lambda s: s["sid"] == sid)
        raise HTTPException(500, "Omzetten kwam niet op gang")
    return {"mode": stand, "url": f"/films/hls/{sid}/index.m3u8", "session": sid,
            # Waar de stream werkelijk begint (bij remux het keyframe vóór
            # start_ms). Speler: filmtijd = offsetMs + eigen tijd, en na het
            # laden nog (startMs - offsetMs) vooruit om op het gevraagde punt
            # te komen.
            "offsetMs": begin, "startMs": max(0, start_ms),
            "durationMs": info["duration_ms"], "mimeType": "application/x-mpegURL",
            "quality": info["niveau"] or "orig"}


@router.get("/films/{movie_id}/file")
def bestand(movie_id: int, user: User = Depends(require_user)):
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        pad, container = m.path, m.container
    finally:
        db.close()
    if not os.path.exists(pad):
        raise HTTPException(404, "Bestand niet bereikbaar")
    ext = Path(pad).suffix.lower().lstrip(".")
    return FileResponse(pad, media_type=_MT.get(ext) or _MT.get(container, "video/mp4"))


# ── HLS-sessies ──────────────────────────────────────────────────────────────
_sessies: dict[str, dict] = {}
_slot = threading.Lock()


def bezet() -> int:
    with _slot:
        return sum(1 for s in _sessies.values() if s["proc"].poll() is None)


def _stop(s: dict) -> None:
    p = s["proc"]
    try:
        if p.poll() is None:
            try:
                p.send_signal(signal.SIGCONT)
            except Exception:
                pass
            p.terminate()
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
    except Exception:
        pass
    shutil.rmtree(s["dir"], ignore_errors=True)


def _stop_sessies(welke) -> None:
    with _slot:
        weg = [sid for sid, s in _sessies.items() if welke(s)]
        oud = [_sessies.pop(sid) for sid in weg]
    for s in oud:
        _stop(s)


def _ffmpeg_cmd(info: dict, stand: str, start_s: float, audio: int, uit: Path) -> list[str]:
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"]
    if start_s > 0:
        cmd += ["-ss", f"{start_s:.3f}"]
    cmd += ["-i", info["path"], "-map", "0:v:0", "-map", f"0:a:{max(0, audio)}?",
            "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1"]
    if stand == "remux":
        cmd += ["-c:v", "copy"]
    else:
        hoogte, maxrate, bufsize, _ = NIVEAUS.get(info.get("niveau") or "", (1080, "10M", "20M", ""))
        hoogte = min(info["height"] or hoogte, hoogte)
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21",
                "-maxrate", maxrate, "-bufsize", bufsize, "-pix_fmt", "yuv420p",
                "-profile:v", "high", "-level", "4.1",
                "-vf", f"scale=-2:'min({hoogte},ih)'",
                "-g", str(SEG_SEC * 24), "-keyint_min", str(SEG_SEC * 24),
                "-sc_threshold", "0",
                "-force_key_frames", f"expr:gte(t,n_forced*{SEG_SEC})",
                "-threads", "4"]
    geluid = NIVEAUS.get(info.get("niveau") or "", (0, "", "", "192k"))[3]
    cmd += ["-c:a", "aac", "-ac", "2", "-b:a", geluid,
            # Tijden laten beginnen bij het startpunt: dan kloppen ze met de
            # rest van de film en kan de speler ze gewoon optellen.
            "-output_ts_offset", f"{start_s:.3f}", "-muxdelay", "0", "-muxpreload", "0",
            "-max_muxing_queue_size", "2048",
            "-f", "hls", "-hls_time", str(SEG_SEC), "-hls_list_size", "0",
            "-hls_playlist_type", "event", "-hls_flags", "independent_segments+temp_file",
            "-hls_segment_filename", str(uit / "s%05d.ts"), str(uit / "ff.m3u8")]
    return cmd


def _start_sessie(user_id: int, info: dict, stand: str, start_ms: int, audio: int) -> str:
    with _slot:
        lopend = sum(1 for s in _sessies.values() if s["proc"].poll() is None)
    if lopend >= max_omzettingen():
        # Vol: de oudste stille sessie mag wijken, anders nee.
        with _slot:
            stil = sorted(((s["last"], sid) for sid, s in _sessies.items()
                           if time.time() - s["last"] > 30), key=lambda x: x[0])
        if stil:
            _stop_sessies(lambda s, sid=stil[0][1]: s["sid"] == sid)
        else:
            raise HTTPException(503, "Er wordt al het maximum aantal films tegelijk omgezet")
    _reaper_starten()
    sid = secrets.token_urlsafe(24)
    uit = HLS_DIR / sid
    uit.mkdir(parents=True, exist_ok=True)
    start_s = start_ms / 1000.0
    cmd = _ffmpeg_cmd(info, stand, start_s, audio, uit)
    log_f = open(uit / "ffmpeg.log", "wb")
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=log_f)
    log_f.close()
    with _slot:
        _sessies[sid] = {"sid": sid, "proc": proc, "dir": uit, "user_id": user_id,
                         "movie_id": info["id"], "start_ms": start_ms, "mode": stand,
                         "last": time.time(), "last_seg": 0, "paused": False,
                         "started": time.time()}
    log.info("HLS %s: film %s, %s vanaf %.0fs", sid[:6], info["id"], stand, start_s)
    return sid


def _wacht_op_begin(s: dict, max_s: float = 30) -> int | None:
    """Wacht op het eerste segment en geef de echte begintijd (ms) terug."""
    eerste = s["dir"] / "s00000.ts"
    eind = time.time() + max_s
    while time.time() < eind:
        if eerste.exists():
            break
        if s["proc"].poll() is not None:
            break
        time.sleep(0.2)
    if not eerste.exists():
        return None
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                            "-show_entries", "stream=start_time", "-of", "csv=p=0",
                            str(eerste)], capture_output=True, timeout=10)
        begin = int(float(r.stdout.decode().strip().split()[0]) * 1000)
    except Exception:
        begin = s["start_ms"]
    s["begin_ms"] = begin
    return begin


def _sessie(sid: str) -> dict:
    with _slot:
        s = _sessies.get(sid)
    if not s:
        raise HTTPException(404, "Sessie verlopen")
    s["last"] = time.time()
    return s


_SEG = re.compile(r"^s(\d{5})\.ts$")


@router.get("/films/hls/{sid}/index.m3u8")
def hls_playlist(sid: str):
    s = _sessie(sid)
    pl = s["dir"] / "ff.m3u8"
    # Wachten tot het eerste segment er is; een gewone 404 laat spelers afhaken.
    eind = time.time() + 25
    while time.time() < eind:
        if pl.exists() and "#EXTINF" in pl.read_text(errors="replace"):
            break
        if s["proc"].poll() is not None:
            break
        time.sleep(0.25)
    if not pl.exists():
        fout = (s["dir"] / "ffmpeg.log").read_text(errors="replace")[-400:] \
            if (s["dir"] / "ffmpeg.log").exists() else ""
        log.warning("HLS %s kwam niet op gang: %s", sid[:6], fout)
        raise HTTPException(500, "Omzetten kwam niet op gang")
    tekst = pl.read_text(errors="replace")
    # Zolang ffmpeg nog bezig is, is dit een EVENT-playlist zonder ENDLIST, en
    # dan beginnen AVPlayer, ExoPlayer en hls.js bij de "live"-rand: aan het
    # eind van wat er al is. EXT-X-START zet ze aan het begin.
    if "#EXT-X-START" not in tekst:
        tekst = tekst.replace("#EXTM3U\n", "#EXTM3U\n#EXT-X-START:TIME-OFFSET=0,PRECISE=YES\n", 1)
    return Response(tekst, media_type="application/vnd.apple.mpegurl",
                    headers={"Cache-Control": "no-cache"})


@router.get("/films/hls/{sid}/{naam}")
def hls_segment(sid: str, naam: str):
    m = _SEG.match(naam)
    if not m:
        raise HTTPException(404, "Onbekend")
    s = _sessie(sid)
    nr = int(m.group(1))
    s["last_seg"] = max(s["last_seg"], nr)
    if s["paused"]:
        _vervolg(s)
    pad = s["dir"] / naam
    eind = time.time() + 20
    while not pad.exists() and time.time() < eind and s["proc"].poll() is None:
        time.sleep(0.2)
    if not pad.exists():
        raise HTTPException(404, "Segment niet (meer) beschikbaar")
    return FileResponse(pad, media_type="video/mp2t", headers={"Cache-Control": "no-cache"})


@router.delete("/films/hls/{sid}")
def hls_stop(sid: str):
    _stop_sessies(lambda s: s["sid"] == sid)
    return {"ok": True}


def _vervolg(s: dict) -> None:
    try:
        s["proc"].send_signal(signal.SIGCONT)
        s["paused"] = False
    except Exception:
        pass


def _hoogste_segment(s: dict) -> int:
    hoogste = -1
    try:
        for n in os.listdir(s["dir"]):
            m = _SEG.match(n)
            if m:
                hoogste = max(hoogste, int(m.group(1)))
    except OSError:
        pass
    return hoogste


_reaper = {"draait": False}


def _reaper_starten() -> None:
    with _slot:
        if _reaper["draait"]:
            return
        _reaper["draait"] = True
    threading.Thread(target=_reaper_lus, daemon=True, name="hls-reaper").start()


def _reaper_lus() -> None:
    while True:
        time.sleep(3)
        try:
            nu = time.time()
            _stop_sessies(lambda s: nu - s["last"] > SESSIE_STIL_SEC)
            with _slot:
                lopend = list(_sessies.values())
            for s in lopend:
                if s["proc"].poll() is not None:
                    continue
                voor = _hoogste_segment(s) - s["last_seg"]
                if not s["paused"] and voor > VOORSPRONG_SEG:
                    try:
                        s["proc"].send_signal(signal.SIGSTOP)
                        s["paused"] = True
                    except Exception:
                        pass
                elif s["paused"] and voor < VOORSPRONG_SEG // 2:
                    _vervolg(s)
        except Exception:
            log.exception("hls-reaper")


def opruimen_bij_start() -> None:
    """Restanten van een vorige container weg (sessies overleven geen herstart)."""
    shutil.rmtree(HLS_DIR, ignore_errors=True)
    HLS_DIR.mkdir(parents=True, exist_ok=True)


# ── Beheer: TMDb-sleutel en handmatig koppelen ───────────────────────────────
class SleutelBody(BaseModel):
    key: str


@router.get("/films/admin/tmdb")
def tmdb_status(_: User = Depends(require_admin)):
    return {"active": tmdb.actief()}


@router.post("/films/admin/tmdb")
def tmdb_sleutel(body: SleutelBody, _: User = Depends(require_admin)):
    zet_meta("tmdb-sleutel", body.key.strip())
    ok = bool(tmdb.zoek("The Matrix", 1999)) if body.key.strip() else False
    return {"active": tmdb.actief(), "works": ok}


@router.get("/films/{movie_id}/match")
def koppel_zoeken(movie_id: int, q: str = "", year: int = 0, user: User = Depends(require_admin)):
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        titel, jaar = q.strip() or m.title, year or m.year or None
    finally:
        db.close()
    return {"results": tmdb.kandidaten(titel, jaar)}


class KoppelBody(BaseModel):
    tmdb_id: int


@router.post("/films/{movie_id}/match")
def koppelen(movie_id: int, body: KoppelBody, user: User = Depends(require_admin)):
    from ..video_scanner import verrijk
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        if not verrijk(db, m, body.tmdb_id):
            raise HTTPException(502, "TMDb gaf niets terug")
        m.tmdb_locked = True
        db.commit()
        return _kort(m, _state(db, user.id, m.id))
    finally:
        db.close()


# ── downloaden om offline te kijken (zoals Netflix) ──────────────────────────
# De app slaat een MP4 op die elke telefoon kan afspelen: H.264 + AAC stereo,
# "faststart". Is het bestand dat al (en vraag je het origineel), dan gaat het
# zo; anders zet de server één keer om naar DATA_DIR/cache/download en bewaart
# dat een tijdje, zodat een afgebroken download kan hervatten (Range) en een
# tweede apparaat niet opnieuw hoeft te wachten. Eén omzetting tegelijk: het is
# geen haast, en afspelen gaat voor.
DL_DIR = config.DATA_DIR / "cache" / "download"
DL_BEWAAR_SEC = 48 * 3600
DL_STANDEN = ("720", "1080", "orig", "ipod")
# Zuiniger dan bij streamen: een download moet over de (trage) thuisverbinding
# + Cloudflare, en op een telefoonscherm zie je het verschil nauwelijks. Zoals
# Netflix: "Standaard" ~0,9 GB per uur, "Hoog" ~2 GB per uur.
# Hoogte, crf, maxrate, bufsize, geluid.
DL_NIVEAUS = {
    "720": (720, "25", "2000k", "4000k", "128k"),
    "1080": (1080, "23", "4500k", "9000k", "160k"),
    "orig": (1080, "21", "8M", "16M", "192k"),
    # iPod video (5G/5.5G), classic en nano 3G/4G: H.264 Baseline "low
    # complexity" tot 640×480, 30 beelden/s, max 1,5 Mbit/s; AAC-LC stereo.
    "ipod": (480, "22", "1500k", "2000k", "128k"),
}
DL_VERSIE = "v2"   # andere instellingen = andere bestanden in de cache
_dl_bezig: dict[str, dict] = {}       # "id-q" → {"proc", "duur_s", "pct"}
_dl_wacht: list[tuple[str, dict]] = []
_dl_slot = threading.Lock()


def _dl_kan_zo(m: Movie) -> bool:
    """Speelt elke telefoon dit bestand zoals het is?"""
    return (m.container in ("mov", "mp4") and m.vcodec == "h264"
            and m.acodec in ("aac", "mp3") and m.pix_fmt in ("", "yuv420p", "yuvj420p"))


def _dl_opruimen() -> None:
    try:
        for f in DL_DIR.glob("*.mp4"):
            if time.time() - f.stat().st_mtime > DL_BEWAAR_SEC:
                f.unlink(missing_ok=True)
        for f in DL_DIR.glob("*.deel.mp4"):
            sleutel = f.name.replace(".deel.mp4", "")
            if sleutel not in _dl_bezig:
                f.unlink(missing_ok=True)
    except Exception:
        pass


def _dl_video_kopie(m: Movie, q: str) -> bool:
    """Kan het beeld zo mee (alleen opnieuw inpakken, seconden werk)?"""
    if q == "ipod":
        return False   # een iPod speelt alleen Baseline zonder extra's: altijd omzetten
    if not (m.vcodec == "h264" and m.pix_fmt in ("", "yuv420p", "yuvj420p")):
        return False
    if q == "orig":
        return True
    hoogte, _, maxrate, _, _ = DL_NIVEAUS[q]
    plafond = int(maxrate.rstrip("k")) if maxrate.endswith("k") else int(maxrate.rstrip("M")) * 1000
    return (m.height or 0) <= hoogte and 0 < _bitrate_kbps(m) <= plafond * 1.2


def _dl_cmd(m: Movie, q: str, uit: Path) -> list[str]:
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
           "-i", m.path, "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
           "-map_metadata", "-1", "-map_chapters", "-1"]
    hoogte, crf, maxrate, bufsize, geluid = DL_NIVEAUS.get(q, DL_NIVEAUS["720"])
    if q == "ipod":
        # Zoals HandBrake's "iPod Legacy": past binnen 640×480, geen B-frames,
        # geen CABAC/8x8dct/weightp, één referentiebeeld. De muxer "ipod" zet
        # het uuid-blok erin dat de iPod video nodig heeft voor 640×480 H.264.
        return cmd + [
            "-c:v", "libx264", "-preset", "medium", "-crf", crf,
            "-maxrate", maxrate, "-bufsize", bufsize, "-pix_fmt", "yuv420p",
            "-profile:v", "baseline", "-level", "3.0",
            "-x264-params", "ref=1:bframes=0:cabac=0:8x8dct=0:weightp=0",
            "-vf", "scale=w='min(640,iw)':h='min(480,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
            "-fpsmax", "30", "-threads", "0",
            "-c:a", "aac", "-ac", "2", "-ar", "44100", "-b:a", geluid,
            "-movflags", "+faststart", "-f", "ipod",
            "-progress", "pipe:1", "-nostats", "-y", str(uit)]
    if _dl_video_kopie(m, q):
        cmd += ["-c:v", "copy"]
    else:
        cmd += ["-c:v", "libx264", "-preset", "veryfast", "-crf", crf,
                "-maxrate", maxrate, "-bufsize", bufsize, "-pix_fmt", "yuv420p",
                "-profile:v", "high", "-level", "4.1",
                "-vf", f"scale=-2:'min({hoogte},ih)'", "-threads", "0"]
    if m.acodec == "aac":
        cmd += ["-c:a", "copy"]
    else:
        cmd += ["-c:a", "aac", "-ac", "2", "-b:a", geluid]
    cmd += ["-movflags", "+faststart",
            "-progress", "pipe:1", "-nostats", "-y", str(uit)]
    return cmd


def _dl_draai(sleutel: str, taak: dict) -> None:
    m_pad, q, duur_s = taak["pad"], taak["q"], taak["duur_s"]
    deel = DL_DIR / f"{sleutel}.deel.mp4"
    klaar = DL_DIR / f"{sleutel}.mp4"
    try:
        proc = subprocess.Popen(_dl_cmd(taak["film"], q, deel), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
        taak["proc"] = proc
        for regel in proc.stdout:  # -progress: "out_time_us=..." regels
            if regel.startswith("out_time_us=") and duur_s > 0:
                try:
                    taak["pct"] = min(99, int(int(regel.split("=")[1]) / 1e6 / duur_s * 100))
                except ValueError:
                    pass
        proc.wait()
        if proc.returncode == 0 and deel.exists():
            deel.rename(klaar)
            log.info("download klaar: %s (%s)", sleutel, m_pad)
        else:
            deel.unlink(missing_ok=True)
            taak["fout"] = True
            log.warning("download omzetten mislukt: %s", sleutel)
    except Exception as e:
        deel.unlink(missing_ok=True)
        taak["fout"] = True
        log.warning("download omzetten mislukt: %s: %s", sleutel, e)
    finally:
        with _dl_slot:
            _dl_bezig.pop(sleutel, None)
            volgende = _dl_wacht.pop(0) if _dl_wacht else None
            if volgende:
                _dl_bezig[volgende[0]] = volgende[1]
        if volgende:
            threading.Thread(target=_dl_draai, args=volgende, daemon=True).start()


@router.get("/films/{movie_id}/download")
def download_info(movie_id: int, q: str = "720", user: Kijker = Depends(require_kijker)):
    """Hoe staat het met een downloadversie? Start het omzetten als dat nodig
    is. {ready, url, size} of {ready: false, progress, queued}."""
    if q not in DL_STANDEN:
        raise HTTPException(400, "Onbekende kwaliteit")
    if not downloads_aan():
        raise HTTPException(403, "Downloaden staat uit op deze server")
    db = SessionLocal()
    try:
        m = _film(db, user, movie_id)
        db.expunge(m)
    finally:
        db.close()
    if not os.path.exists(m.path):
        raise HTTPException(404, "Bestand niet bereikbaar")
    # Het bestand zelf is al goed en klein genoeg (nooit voor een iPod).
    if q != "ipod" and _dl_kan_zo(m) and (q == "orig" or _dl_video_kopie(m, q)):
        return {"ready": True, "url": f"/films/{m.id}/file", "size": m.size, "quality": "orig"}
    sleutel = f"{m.id}-{q}-{DL_VERSIE}"
    DL_DIR.mkdir(parents=True, exist_ok=True)
    klaar = DL_DIR / f"{sleutel}.mp4"
    if klaar.exists():
        return {"ready": True, "url": f"/films/{m.id}/download/{q}-{DL_VERSIE}.mp4", "size": klaar.stat().st_size,
                "quality": q}
    with _dl_slot:
        taak = _dl_bezig.get(sleutel) or next((t for s, t in _dl_wacht if s == sleutel), None)
        if taak and taak.get("fout"):
            taak = None
        if not taak:
            _dl_opruimen()
            taak = {"pad": m.path, "q": q, "duur_s": (m.duration_ms or 0) / 1000, "pct": 0, "film": m}
            if _dl_bezig:
                _dl_wacht.append((sleutel, taak))
            else:
                _dl_bezig[sleutel] = taak
                threading.Thread(target=_dl_draai, args=(sleutel, taak), daemon=True).start()
        wachtend = sleutel not in _dl_bezig
    return {"ready": False, "progress": taak.get("pct", 0), "queued": wachtend}


@router.get("/films/{movie_id}/download/{naam}.mp4")
def download_bestand(movie_id: int, naam: str, user: Kijker = Depends(require_kijker)):
    if not re.fullmatch(r"(720|1080|orig|ipod)-v\d+", naam):
        raise HTTPException(404, "Onbekend")
    db = SessionLocal()
    try:
        _film(db, user, movie_id)
    finally:
        db.close()
    pad = DL_DIR / f"{movie_id}-{naam}.mp4"
    if not pad.exists():
        raise HTTPException(404, "Nog niet klaar")
    os.utime(pad)  # in gebruik: nog niet opruimen
    return FileResponse(pad, media_type="video/mp4")


# ── Beheer → Cinema ──────────────────────────────────────────────────────────
# Instellingen in de meta-tabel (net als de TMDb-sleutel), met de omgeving als
# standaard. Zo kun je ze in Beheer wijzigen zonder de container te herstarten.
def max_omzettingen() -> int:
    try:
        return max(1, min(4, int(_meta("cinema-max-omzettingen") or config.MAX_VIDEO_TRANSCODES)))
    except ValueError:
        return config.MAX_VIDEO_TRANSCODES


def downloads_aan() -> bool:
    return (_meta("cinema-downloads") or "aan") != "uit"


def _map_mb(pad: Path) -> int:
    totaal = 0
    try:
        for f in pad.rglob("*"):
            if f.is_file():
                totaal += f.stat().st_size
    except Exception:
        pass
    return round(totaal / 1e6)


@router.get("/films/admin/cinema")
def cinema_beheer(_: User = Depends(require_admin)):
    db = SessionLocal()
    try:
        namen = {u.id: (u.display_name or u.email) for u in db.query(User).all()}
        profielen = {p.id: (p.naam, p.user_id) for p in db.query(FilmProfiel).all()}

        def wie(sleutel: int) -> str:
            if sleutel > 0:
                return namen.get(sleutel, "?")
            naam, uid = profielen.get(-sleutel, ("?", 0))
            return f"{namen.get(uid, '?')} · {naam}"

        with _slot:
            sessies = [dict(s) for s in _sessies.values() if s["proc"].poll() is None]
        nu = []
        for s in sessies:
            m = db.get(Movie, s["movie_id"])
            titel = m.title if m else "?"
            if m and m.show_id:
                sh = db.get(Show, m.show_id)
                titel = f"{sh.title if sh else ''} S{m.season}:A{m.episode} · {m.title}"
            nu.append({"id": s["sid"], "titel": titel, "wie": wie(s["user_id"]), "stand": s["mode"],
                       "sinds": int(s["started"]), "stil": int(time.time() - s["last"])})
        with _dl_slot:
            dl = [(k, dict(t)) for k, t in _dl_bezig.items()] + [(k, dict(t)) for k, t in _dl_wacht]
        downloads = []
        for k, t in dl:
            m = db.get(Movie, int(k.split("-")[0]))
            downloads.append({"titel": m.title if m else "?", "kwaliteit": t["q"], "procent": t.get("pct", 0),
                              "wacht": k not in _dl_bezig})
        films_n = db.query(Movie).filter(Movie.show_id == 0).count()
        series_n = db.query(Show).count()
        profielen_n = db.query(FilmProfiel).count()
    finally:
        db.close()
    return {
        "instellingen": {"maxOmzettingen": max_omzettingen(), "downloads": downloads_aan()},
        "nu": nu, "downloads": downloads,
        "opslag": {"omzettingen": _map_mb(HLS_DIR), "downloads": _map_mb(DL_DIR),
                   "beeldjes": _map_mb(TRICK_DIR), "ondertitels": _map_mb(SUB_CACHE)},
        "tmdb": tmdb.actief(), "films": films_n, "series": series_n, "profielen": profielen_n,
    }


class CinemaBody(BaseModel):
    maxOmzettingen: int | None = None
    downloads: bool | None = None


@router.post("/films/admin/cinema")
def cinema_instellen(body: CinemaBody, _: User = Depends(require_admin)):
    if body.maxOmzettingen is not None:
        zet_meta("cinema-max-omzettingen", str(max(1, min(4, body.maxOmzettingen))))
    if body.downloads is not None:
        zet_meta("cinema-downloads", "aan" if body.downloads else "uit")
    return {"maxOmzettingen": max_omzettingen(), "downloads": downloads_aan()}


@router.post("/films/admin/cinema/stop/{sid}")
def cinema_stop(sid: str, _: User = Depends(require_admin)):
    _stop_sessies(lambda s: s["sid"] == sid)
    return {"ok": True}


@router.post("/films/admin/cinema/opruimen/{soort}")
def cinema_opruimen(soort: str, _: User = Depends(require_admin)):
    """Ruimte terugwinnen. Omzettingen die nu lopen en downloads die nu gemaakt
    worden blijven staan."""
    if soort == "downloads":
        with _dl_slot:
            bezig = set(_dl_bezig)
        for f in DL_DIR.glob("*.mp4"):
            if not any(f.name.startswith(b) for b in bezig):
                f.unlink(missing_ok=True)
    elif soort == "beeldjes":
        shutil.rmtree(TRICK_DIR, ignore_errors=True)
    elif soort == "omzettingen":
        with _slot:
            stil = [sid for sid, s in _sessies.items() if time.time() - s["last"] > 30]
        _stop_sessies(lambda s: s["sid"] in stil)
    else:
        raise HTTPException(400, "Onbekend")
    return {"ok": True}
