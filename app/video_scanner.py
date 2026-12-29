"""Scanner voor filmbibliotheken (Library.kind == "movies").

Wordt aangeroepen vanuit scanner.scan_library, zodat "scan" en "scan alles" in
Beheer gewoon werken en de voortgang in dezelfde scanstatus verschijnt.

Per videobestand:
  1. titel en jaar uit de bestandsnaam (of de mapnaam): "Naam (1999).mkv",
     "Naam.1999.1080p.BluRay.x264.mkv", en "{tmdb-603}" voor een vaste koppeling;
  2. ffprobe: duur, container, codecs, resolutie, audiosporen, ondertitels;
  3. losse ondertitels ernaast: "Naam.srt", "Naam.nl.srt", "Naam.en.forced.vtt";
  4. TMDb (als er een sleutel is): samenvatting, genres, cast, poster, achtergrond;
  5. geen achtergrond (geen TMDb, geen fanart.jpg)? Dan een beeld uit de film zelf.

Alleen-lezen op VIDEO_DIR. Posters gaan naar DATA_DIR/artwork/movies.

Een herscan slaat bestanden over waarvan grootte en mtime niet veranderd zijn,
tenzij full=True. Een film zonder TMDb-match wordt bij elke scan opnieuw
geprobeerd (misschien is er intussen een sleutel ingesteld).
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
from pathlib import Path

from sqlalchemy import select

from . import config, tmdb
from .db import SessionLocal
from .models import Library, LibraryFolder, Movie, Show, UserMovieList, UserMovieState, UserShowList

log = logging.getLogger("jltamp.films")

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".mov", ".avi", ".webm", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg"}
SUB_EXT = {".srt", ".vtt"}
# Mappen met bijwerk, niet met films.
OVERSLAAN = {"extras", "featurettes", "trailers", "behind the scenes", "deleted scenes",
             "interviews", "scenes", "shorts", "samples", "sample", "@eadir", ".@__thumb",
             "#recycle", "@recycle"}

POSTER_DIR = config.ARTWORK_DIR / "movies"

# Tekst-ondertitels die ffmpeg naar WebVTT kan omzetten. Beeld-ondertitels
# (PGS van een Blu-ray, VobSub van een dvd) kunnen dat niet; die tonen we niet.
TEKST_SUBS = {"subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text"}

_TAALNAMEN = {
    "nl": "Nederlands", "nld": "Nederlands", "dut": "Nederlands",
    "en": "Engels", "eng": "Engels", "de": "Duits", "deu": "Duits", "ger": "Duits",
    "fr": "Frans", "fra": "Frans", "fre": "Frans", "es": "Spaans", "spa": "Spaans",
    "it": "Italiaans", "ita": "Italiaans", "fy": "Fries", "fry": "Fries",
    "ja": "Japans", "jpn": "Japans", "sv": "Zweeds", "swe": "Zweeds",
    "da": "Deens", "dan": "Deens", "no": "Noors", "nor": "Noors",
}

_ALIAS = {"dutch": "nl", "nederlands": "nl", "nl-nl": "nl", "english": "en", "engels": "en",
          "en-us": "en", "en-gb": "en", "german": "de", "deutsch": "de", "french": "fr",
          "spanish": "es", "italian": "it", "frysk": "fy", "fries": "fy"}

# Alles na het jaar in een releasenaam is ruis; dit vangt ook de gevallen
# zonder jaar ("Naam.1080p.WEB-DL.mkv").
_RUIS = re.compile(
    r"\b(2160p|1080p|1080i|720p|576p|480p|4k|uhd|hdr10?\+?|hdr|dv|dolby ?vision|"
    r"bluray|blu-ray|bdrip|brrip|bdremux|remux|web-?dl|web-?rip|webrip|web|hdtv|"
    r"dvdrip|dvd|hdrip|x264|x265|h ?264|h ?265|hevc|avc|xvid|divx|aac|ac3|eac3|dts|"
    r"dts-hd|truehd|atmos|ddp?5 ?1|5 ?1|7 ?1|10bit|8bit|proper|repack|extended|"
    r"unrated|directors ?cut|remastered|imax|multi|nlsubs|nl ?subs|subbed|dubbed)\b",
    re.IGNORECASE)
_JAAR = re.compile(r"(?<!\d)(19[0-9]{2}|20[0-9]{2})(?!\d)")
_TMDB_TAG = re.compile(r"\{tmdb-?(\d+)\}|\[tmdbid-?(\d+)\]", re.IGNORECASE)


# ── bestandsnaam → titel + jaar ──────────────────────────────────────────────
def ontleed_naam(naam: str) -> tuple[str, int, int]:
    """(titel, jaar of 0, tmdb-id of 0) uit een bestands- of mapnaam zonder extensie."""
    tmdb_id = 0
    m = _TMDB_TAG.search(naam)
    if m:
        tmdb_id = int(m.group(1) or m.group(2))
        naam = _TMDB_TAG.sub(" ", naam)
    s = naam
    # Punten en underscores als woordscheiding, maar niet in "Dr. No" of
    # afkortingen met spaties eromheen: alleen als er geen spaties in staan.
    if " " not in s.strip():
        s = s.replace(".", " ").replace("_", " ")
    else:
        s = s.replace("_", " ")
    s = re.sub(r"[\[\(]\s*[\]\)]", " ", s)

    jaar = 0
    titel = s
    # Het laatste jaar dat niet aan het begin staat: "2001 A Space Odyssey 1968",
    # "Blade Runner 2049 (2017)".
    jaren = [m for m in _JAAR.finditer(s) if m.start() > 0]
    if jaren:
        m = jaren[-1]
        jaar = int(m.group(1))
        titel = s[:m.start()]
    else:
        r = _RUIS.search(s)
        if r and r.start() > 0:
            titel = s[:r.start()]
    titel = re.sub(r"[\(\[\{]+\s*$", "", titel)
    titel = re.sub(r"\s+-\s*$", "", titel)
    titel = re.sub(r"\s{2,}", " ", titel).strip(" -.([")
    return titel or naam.strip(), jaar, tmdb_id


# ── series: "Naam S01E02 Titel.mkv", "Naam 1x02.mkv" ─────────────────────────
_AFL = re.compile(
    r"(?:^|[\s._\-\[(])[Ss](\d{1,2})[\s._\-]?[Ee](\d{1,3})(?:-?[Ee]\d{1,3})*"
    r"|(?:^|[\s._\-\[(])(\d{1,2})x(\d{2,3})(?=$|[\s._\-\])])")
_SEIZOENMAP = re.compile(r"^(season|seizoen|staffel|saison|serie|series|s)[\s._-]*\d{1,2}$|^specials$",
                         re.IGNORECASE)
# Mappen die alleen series bij elkaar houden, geen serie zelf.
_SERIEBAK = {"series", "serie", "tv", "tv shows", "tvshows", "shows", "serien", "televisie"}


def ontleed_aflevering(video: Path, root: Path) -> dict | None:
    """Is dit een aflevering? Dan {key, show, jaar, tmdb, seizoen, aflevering, titel}.

    De serie is de map boven de seizoenmap ("Serie (2008)/Seizoen 1/..."), of de
    map waar het bestand in staat; ligt het los (of in "Series/"), dan het stuk
    van de bestandsnaam vóór S01E02."""
    m = _AFL.search(video.stem)
    if not m:
        return None
    seizoen = int(m.group(1) or m.group(3))
    afl = int(m.group(2) or m.group(4))
    try:
        mappen = list(video.relative_to(root).parts[:-1])
    except ValueError:
        mappen = []
    if mappen and _SEIZOENMAP.match(mappen[-1].strip()):
        mappen.pop()
    if mappen and mappen[-1].strip().lower() not in _SERIEBAK:
        bron = mappen[-1]
        key = str(root.joinpath(*mappen))
    else:
        bron = video.stem[:m.start()]
        bron_netjes = re.sub(r"[\s._\-]+", " ", bron).strip().lower()
        key = str(root.joinpath(*mappen)) + "/#" + bron_netjes
    show, jaar, tmdb_id = ontleed_naam(bron)
    rest = video.stem[m.end():]
    if " " not in rest.strip():
        rest = rest.replace(".", " ").replace("_", " ")
    r = _RUIS.search(rest)
    if r:
        rest = rest[:r.start()]
    titel = re.sub(r"\s{2,}", " ", rest).strip(" -._[]()")
    return {"key": key, "show": show or bron.strip() or "Serie", "jaar": jaar, "tmdb": tmdb_id,
            "seizoen": seizoen, "aflevering": afl, "titel": titel}


def _sorteer(titel: str) -> str:
    t = titel.lower().strip()
    for lidwoord in ("the ", "de ", "het ", "een ", "a ", "an ", "die ", "der ", "le ", "la "):
        if t.startswith(lidwoord) and len(t) > len(lidwoord) + 1:
            return t[len(lidwoord):]
    return t


# ── ffprobe ──────────────────────────────────────────────────────────────────
def probe(path: Path) -> dict:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, timeout=90, check=False)
        return json.loads(out.stdout.decode("utf-8", "replace") or "{}")
    except Exception as e:
        log.warning("ffprobe %s: %s", path, e)
        return {}


def _taal(tags: dict) -> str:
    return (tags.get("language") or tags.get("LANGUAGE") or "").lower()


def _taalnaam(code: str) -> str:
    return _TAALNAMEN.get(code.lower(), code.upper() if code else "Onbekend")


def streams_uit(info: dict) -> dict:
    """De velden van Movie die uit ffprobe komen."""
    fmt = info.get("format") or {}
    streams = info.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    subs = [s for s in streams if s.get("codec_type") == "subtitle"]
    try:
        duur = int(float(fmt.get("duration") or 0) * 1000)
    except ValueError:
        duur = 0
    sporen = []
    for i, a in enumerate(audio):
        tags = a.get("tags") or {}
        sporen.append({
            "index": i, "codec": a.get("codec_name") or "",
            "channels": int(a.get("channels") or 0),
            "language": _taal(tags), "title": tags.get("title") or "",
            "default": bool((a.get("disposition") or {}).get("default")),
        })
    ondertitels = []
    for i, s in enumerate(subs):
        tags = s.get("tags") or {}
        codec = s.get("codec_name") or ""
        ondertitels.append({
            "kind": "embedded", "index": i, "codec": codec,
            "language": _taal(tags), "title": tags.get("title") or "",
            "forced": bool((s.get("disposition") or {}).get("forced")),
            "text": codec in TEKST_SUBS,
        })
    return {
        "duration_ms": duur,
        "container": (fmt.get("format_name") or "").split(",")[0],
        "vcodec": (video or {}).get("codec_name") or "",
        "width": int((video or {}).get("width") or 0),
        "height": int((video or {}).get("height") or 0),
        "pix_fmt": (video or {}).get("pix_fmt") or "",
        "acodec": (audio[0].get("codec_name") or "") if audio else "",
        "audio_tracks": sporen,
        "embedded_subs": ondertitels,
    }


def losse_ondertitels(video: Path, buren: list[str]) -> list[dict]:
    """Ondertitelbestanden naast de film. `buren` = namen in dezelfde map."""
    stam = video.stem.lower()
    alleen_deze = sum(1 for n in buren if Path(n).suffix.lower() in VIDEO_EXT) == 1
    uit = []
    for n in sorted(buren):
        p = Path(n)
        if p.suffix.lower() not in SUB_EXT:
            continue
        s = p.stem.lower()
        if s == stam:
            rest = ""
        elif s.startswith(stam + "."):
            rest = s[len(stam) + 1:]
        elif alleen_deze:
            # Eén film in de map: "nl.srt" of "Dutch.srt" hoort daar ook bij.
            rest = s
        else:
            continue
        delen = [d for d in rest.split(".") if d]
        forced = "forced" in delen
        taal = next((d for d in delen if d in _TAALNAMEN), "")
        if not taal:
            taal = next((_ALIAS[d] for d in delen if d in _ALIAS), "")
        uit.append({"kind": "file", "file": n, "language": taal, "forced": forced,
                    "title": "", "text": True})
    return uit


# ── TMDb ─────────────────────────────────────────────────────────────────────
def verrijk(db, film: Movie, tmdb_id: int = 0) -> bool:
    """Haal TMDb-gegevens op en sla ze op. True als het lukte."""
    if not tmdb.actief():
        return False
    if not tmdb_id:
        res = tmdb.zoek(film.title, film.year or None)
        if not res:
            return False
        tmdb_id = int(res[0].get("id") or 0)
    d = tmdb.details(tmdb_id) if tmdb_id else None
    if not d:
        return False
    film.tmdb_id = d["tmdb_id"]
    if d["title"]:
        film.title = d["title"]
        film.sort_title = _sorteer(d["title"])
    film.original_title = d["original_title"]
    film.year = d["year"] or film.year
    film.summary = d["summary"]
    film.tagline = d["tagline"]
    film.genres = json.dumps(d["genres"], ensure_ascii=False)
    film.cast = json.dumps(d["cast"], ensure_ascii=False)
    film.director = d["director"]
    film.rating = d["rating"]
    film.content_rating = d["content_rating"]
    if not film.duration_ms and d["runtime_min"]:
        film.duration_ms = d["runtime_min"] * 60_000
    POSTER_DIR.mkdir(parents=True, exist_ok=True)
    if d["poster"]:
        film.poster_path = tmdb.bewaar_plaatje(
            d["poster"], "w500", POSTER_DIR / f"{film.id}-poster.jpg") or film.poster_path
    if d["backdrop"]:
        film.backdrop_path = tmdb.bewaar_plaatje(
            d["backdrop"], "w1280", POSTER_DIR / f"{film.id}-backdrop.jpg") or film.backdrop_path
    return True


def _serie_plaatje(show: Show, namen: tuple[str, ...]) -> str:
    """poster.jpg / fanart.jpg in de map van de serie (als dat een echte map is)."""
    map_ = Path(show.path)
    if "#" in show.path or not map_.is_dir():
        return ""
    for n in namen:
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            pad = map_ / f"{n}{ext}"
            if pad.exists():
                return str(pad)
    return ""


def verrijk_serie(db, show: Show, afleveringen: list[Movie]) -> None:
    """Serie en afleveringen aanvullen uit TMDb (als er een sleutel is), en
    eigen plaatjes in de map voorrang geven."""
    if tmdb.actief():
        try:
            if not show.tmdb_id:
                res = tmdb.zoek_tv(show.title, show.year or None)
                show.tmdb_id = int(res[0].get("id") or 0) if res else 0
            d = tmdb.tv_details(show.tmdb_id) if show.tmdb_id else None
            if d:
                show.title = d["title"] or show.title
                show.sort_title = _sorteer(show.title)
                show.original_title = d["original_title"]
                show.year = d["year"] or show.year
                show.summary = d["summary"]
                show.genres = json.dumps(d["genres"], ensure_ascii=False)
                show.cast = json.dumps(d["cast"], ensure_ascii=False)
                show.creators = d["creators"]
                show.rating = d["rating"]
                show.content_rating = d["content_rating"]
                POSTER_DIR.mkdir(parents=True, exist_ok=True)
                if d["poster"]:
                    show.poster_path = tmdb.bewaar_plaatje(
                        d["poster"], "w500", POSTER_DIR / f"show{show.id}-poster.jpg") or show.poster_path
                if d["backdrop"]:
                    show.backdrop_path = tmdb.bewaar_plaatje(
                        d["backdrop"], "w1280", POSTER_DIR / f"show{show.id}-backdrop.jpg") or show.backdrop_path
                seizoenen: dict[int, dict] = {}
                for a in afleveringen:
                    if a.season not in seizoenen:
                        seizoenen[a.season] = tmdb.seizoen(show.tmdb_id, a.season)
                    info = seizoenen[a.season].get(a.episode)
                    if not info:
                        continue
                    if info["title"]:
                        a.title = info["title"]
                    a.summary = info["summary"] or a.summary
                    a.genres = show.genres
                    if info["still"] and not a.backdrop_path.endswith("-still-tmdb.jpg"):
                        a.backdrop_path = tmdb.bewaar_plaatje(
                            info["still"], "w780", POSTER_DIR / f"{a.id}-still-tmdb.jpg") or a.backdrop_path
        except Exception:
            log.exception("TMDb serie %s", show.title)
    for veld, namen in (("poster_path", ("poster", "folder", "cover")),
                        ("backdrop_path", ("fanart", "backdrop", "background"))):
        lokaal = _serie_plaatje(show, namen)
        if lokaal:
            setattr(show, veld, lokaal)
    if not show.backdrop_path and afleveringen:
        eerste = sorted(afleveringen, key=lambda a: (a.season, a.episode))
        show.backdrop_path = next((a.backdrop_path for a in eerste if a.backdrop_path), "")


def _lokale_poster(video: Path, buren: list[str]) -> str:
    """poster.jpg / folder.jpg / <naam>-poster.jpg naast de film (zoals Plex)."""
    stam = video.stem.lower()
    kandidaten = [f"{stam}-poster", f"{stam}.poster", "poster", "folder", "cover", "movie"]
    lager = {n.lower(): n for n in buren}
    for k in kandidaten:
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            if k + ext in lager:
                return str(video.parent / lager[k + ext])
    return ""


def _lokale_achtergrond(video: Path, buren: list[str]) -> str:
    stam = video.stem.lower()
    lager = {n.lower(): n for n in buren}
    for k in (f"{stam}-fanart", "fanart", "backdrop", "background"):
        for ext in (".jpg", ".jpeg", ".png", ".webp"):
            if k + ext in lager:
                return str(video.parent / lager[k + ext])
    return ""


# ── de scan ──────────────────────────────────────────────────────────────────
def _beeld_uit_film(film: Movie) -> str:
    """Een beeld uit de film zelf als achtergrond, zoals Plex dat doet: zonder
    TMDb en zonder eigen fanart.jpg is een rij kaarten anders een rij grijze
    vlakken. Een kwart in de film (de begintitels zijn vaak zwart), op 1280
    breed. Gaat naar DATA_DIR — nooit naast de film, want die map is alleen-lezen.
    TMDb of een eigen fanart.jpg wint later gewoon van dit beeld."""
    if not film.duration_ms:
        return ""
    uit = POSTER_DIR / f"{film.id}-still.jpg"
    if uit.exists() and uit.stat().st_size > 0:
        return str(uit)
    POSTER_DIR.mkdir(parents=True, exist_ok=True)
    tel = max(5.0, film.duration_ms / 1000 * 0.25)
    tijdelijk = uit.with_suffix(".deel.jpg")
    try:
        subprocess.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-y", "-ss", f"{tel:.1f}", "-i", film.path,
             "-frames:v", "1", "-vf", "scale=1280:-2", "-q:v", "3", str(tijdelijk)],
            timeout=60, check=True, capture_output=True)
        tijdelijk.replace(uit)
        return str(uit)
    except Exception as e:  # kapot bestand, ffmpeg te traag: dan zonder beeld
        log.info("geen beeld uit %s: %s", film.path, e)
        tijdelijk.unlink(missing_ok=True)
        return ""


def _videobestanden(root: Path):
    """(pad, namen-in-map) voor elk videobestand onder root."""
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames
                       if d.lower() not in OVERSLAAN and not d.startswith(".")]
        if ".jltampignore" in filenames or ".plexignore" in filenames:
            # Hele map overslaan; patronen per bestand zijn hier niet nodig.
            dirnames[:] = []
            continue
        for fn in filenames:
            p = Path(dirpath) / fn
            if fn.startswith(".") or p.suffix.lower() not in VIDEO_EXT:
                continue
            if re.search(r"(^|[\W_])(sample|trailer)([\W_]|$)", p.stem, re.IGNORECASE):
                continue
            yield p, filenames


def _titelbron(video: Path, root: Path) -> str:
    """Bestandsnaam, tenzij die nietszeggend is ("movie.mkv", "VTS_01_1"):
    dan de mapnaam, zoals bij "The Matrix (1999)/movie.mkv"."""
    stam = video.stem
    titel, jaar, _ = ontleed_naam(stam)
    if video.parent != root:
        map_titel, map_jaar, map_tmdb = ontleed_naam(video.parent.name)
        if map_tmdb or (map_jaar and not jaar) or len(titel) < 3 \
                or titel.lower() in ("movie", "film", "video") \
                or re.match(r"^(vts|title|track)\s*\d", titel, re.IGNORECASE):
            return video.parent.name
    return stam


def scan_movies(library_id: int, full: bool = False) -> dict:
    from . import scanner  # uitgesteld: scanner importeert ons ook
    state, cancel = scanner._scan_state, scanner._scan_cancel
    db = SessionLocal()
    t0 = time.time()
    nieuw = 0
    try:
        lib = db.get(Library, library_id)
        if not lib:
            return scanner.scan_state()
        folders = [f.path for f in db.execute(
            select(LibraryFolder).where(LibraryFolder.library_id == library_id)).scalars()]
        cancel["flag"] = False
        state.update(scanning=True, started=int(time.time()), library=lib.name,
                     library_id=library_id, tracks=0, cancelled=False, current="")

        bestaand = {m.path: m for m in db.execute(
            select(Movie).where(Movie.library_id == library_id)).scalars()}
        series = {sh.path: sh for sh in db.execute(
            select(Show).where(Show.library_id == library_id)).scalars()}
        te_verrijken: set[int] = set()  # series met nieuwe of gewijzigde afleveringen
        gezien: set[str] = set()
        bereikbaar = []  # mappen die er echt zijn: alleen daarbinnen opruimen

        for folder in folders:
            root = Path(folder)
            if not config.video_path_is_allowed(folder) or not root.is_dir():
                log.warning("filmmap %s niet bereikbaar of niet toegestaan", folder)
                continue
            bereikbaar.append(folder)
            for video, buren in _videobestanden(root):
                if cancel["flag"]:
                    break
                sp = str(video)
                gezien.add(sp)
                try:
                    st = video.stat()
                except OSError:
                    continue
                film = bestaand.get(sp)
                ongewijzigd = film and film.size == st.st_size and film.mtime == int(st.st_mtime)
                if ongewijzigd and not full:
                    # Wel even kijken of er intussen een eigen poster naast staat.
                    for veld, zoeker in (("poster_path", _lokale_poster),
                                         ("backdrop_path", _lokale_achtergrond)):
                        lokaal = zoeker(video, buren)
                        if lokaal and getattr(film, veld) != lokaal:
                            setattr(film, veld, lokaal)
                            db.commit()
                    if not film.backdrop_path:
                        film.backdrop_path = _beeld_uit_film(film)
                        db.commit()
                    # Wel nog proberen te matchen als dat vorige keer niet lukte.
                    if film.show_id:
                        sh = db.get(Show, film.show_id)
                        if sh and (full or (tmdb.actief() and not sh.tmdb_id)):
                            te_verrijken.add(sh.id)
                    elif not film.tmdb_id and tmdb.actief():
                        state["current"] = film.title
                        try:
                            verrijk(db, film)
                            db.commit()
                        except Exception:
                            log.exception("TMDb %s", sp)
                            db.rollback()
                    continue

                titel, jaar, vaste_tmdb = ontleed_naam(_titelbron(video, root))
                afl = ontleed_aflevering(video, root)
                if afl:
                    titel = afl["titel"] or f"Aflevering {afl['aflevering']}"
                state["current"] = f"{titel} ({jaar})" if jaar else titel
                info = streams_uit(probe(video))
                subs = info.pop("embedded_subs") + losse_ondertitels(video, buren)
                sporen = info.pop("audio_tracks")

                if not film:
                    film = Movie(library_id=library_id, path=sp, added_at=int(time.time()),
                                 title=titel, sort_title=_sorteer(titel), year=jaar)
                    db.add(film)
                    db.flush()
                    nieuw += 1
                elif not film.tmdb_locked and not film.tmdb_id:
                    film.title, film.sort_title, film.year = titel, _sorteer(titel), jaar
                if afl:
                    sh = series.get(afl["key"])
                    if not sh:
                        sh = Show(library_id=library_id, path=afl["key"], added_at=int(time.time()),
                                  title=afl["show"], sort_title=_sorteer(afl["show"]), year=afl["jaar"],
                                  tmdb_id=afl["tmdb"])
                        db.add(sh)
                        db.flush()
                        series[afl["key"]] = sh
                    film.show_id, film.season, film.episode = sh.id, afl["seizoen"], afl["aflevering"]
                    film.year = sh.year or film.year
                    if not film.tmdb_id:
                        film.title = titel
                    film.sort_title = f"{afl['seizoen']:03d}{afl['aflevering']:04d}"
                    te_verrijken.add(sh.id)
                film.size, film.mtime = st.st_size, int(st.st_mtime)
                for k, v in info.items():
                    setattr(film, k, v)
                film.audio_tracks = json.dumps(sporen, ensure_ascii=False)
                film.subtitles = json.dumps(subs, ensure_ascii=False)

                if not afl and not film.tmdb_locked and (full or not film.tmdb_id or vaste_tmdb):
                    try:
                        verrijk(db, film, vaste_tmdb or (film.tmdb_id if full else 0))
                    except Exception:
                        log.exception("TMDb %s", sp)
                # Eigen plaatjes naast de film gaan voor; anders TMDb.
                lokaal = _lokale_poster(video, buren)
                if lokaal:
                    film.poster_path = lokaal
                lokaal = _lokale_achtergrond(video, buren)
                if lokaal:
                    film.backdrop_path = lokaal
                if not film.backdrop_path or not Path(film.backdrop_path).exists():
                    film.backdrop_path = _beeld_uit_film(film)
                db.commit()
                state["tracks"] = state.get("tracks", 0) + 1
            if cancel["flag"]:
                break

        # Series aanvullen (TMDb, eigen plaatjes, achtergrond uit een aflevering).
        for sid in te_verrijken:
            sh = db.get(Show, sid)
            if not sh:
                continue
            state["current"] = sh.title
            afleveringen = list(db.execute(select(Movie).where(Movie.show_id == sid)).scalars())
            verrijk_serie(db, sh, afleveringen)
            db.commit()

        # Weg van schijf → weg uit de bibliotheek. Alleen als de scan afliep en
        # de map bereikbaar was: een NFS-share die even weg is mag niet de hele
        # bibliotheek (en ieders kijkvoortgang) leeghalen.
        if not cancel["flag"]:
            for pad, film in bestaand.items():
                if pad in gezien:
                    continue
                if not any(pad == f or pad.startswith(f.rstrip("/") + "/") for f in bereikbaar):
                    continue
                db.query(UserMovieState).filter(UserMovieState.movie_id == film.id).delete()
                db.query(UserMovieList).filter(UserMovieList.movie_id == film.id).delete()
                db.delete(film)
            db.commit()
            # Series zonder afleveringen (alles verplaatst of weg).
            for sh in list(series.values()):
                if not db.execute(select(Movie.id).where(Movie.show_id == sh.id).limit(1)).first():
                    db.query(UserShowList).filter(UserShowList.show_id == sh.id).delete()
                    db.delete(sh)
            db.commit()

        lib.track_count = db.query(Movie).filter(Movie.library_id == library_id, Movie.show_id == 0).count()
        lib.last_scan_at = int(time.time())
        lib.last_scan_ms = int((time.time() - t0) * 1000)
        db.commit()
        state["tracks"] = lib.track_count
        log.info("filmscan %s: %s films, %s nieuw", lib.name, lib.track_count, nieuw)
    except Exception:
        log.exception("filmscan mislukt")
        db.rollback()
    finally:
        db.close()
        state.update(scanning=False, last_ms=int((time.time() - t0) * 1000), library="",
                     library_id=0, cancelled=cancel["flag"], current="")
    return scanner.scan_state()
