"""Hetzelfde nummer, maar uit een andere bibliotheek.

Kiest iemand in de app de bieb "High-Res FLAC" (kop X-JLTamp-Bieb, zie
deps.require_user), dan wil hij overal alleen die bieb horen — ook in zijn
afspeellijsten en de tegels op Home, die naar nummers in de gewone (mp3-)bieb
wijzen. Daarom: per nummer de versie uit de gekozen bieb (zelfde artiest en
titel). Is die er niet, dan valt het nummer in die stand weg.
"""
from __future__ import annotations

import re
import threading
import time

from sqlalchemy import select

from .models import Track

_cache: dict[int, tuple[float, dict[tuple[str, str], int]]] = {}
_slot = threading.Lock()
TTL = 600


def _norm(s: str | None) -> str:
    return re.sub(r"\W+", " ", (s or "").lower()).strip()


def _sleutels(t: Track) -> set[tuple[str, str]]:
    titel = _norm(t.title)
    return {(_norm(a), titel) for a in (t.orig_artist, t.artist_name, t.album_artist) if a}


def _index(db, bieb: int) -> dict[tuple[str, str], int]:
    with _slot:
        hit = _cache.get(bieb)
        if hit and time.time() - hit[0] < TTL:
            return hit[1]
    idx: dict[tuple[str, str], int] = {}
    for t in db.execute(select(Track).where(Track.library_id == bieb)).scalars():
        for k in _sleutels(t):
            idx.setdefault(k, t.id)
    with _slot:
        _cache[bieb] = (time.time(), idx)
    return idx


def in_bieb(db, tracks: list[Track], bieb: int) -> list[Track | None]:
    """Per nummer de versie uit `bieb`, of None als die er niet is."""
    idx = None
    uit: list[Track | None] = []
    nodig: dict[int, int] = {}
    for t in tracks:
        if t.library_id == bieb:
            continue
        idx = idx if idx is not None else _index(db, bieb)
        for k in _sleutels(t):
            if k in idx:
                nodig[t.id] = idx[k]
                break
    andere = {x.id: x for x in db.execute(select(Track).where(Track.id.in_(set(nodig.values())))).scalars()} if nodig else {}
    for t in tracks:
        if t.library_id == bieb:
            uit.append(t)
        else:
            uit.append(andere.get(nodig.get(t.id, -1)))
    return uit
