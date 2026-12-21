from __future__ import annotations
import re
from datetime import datetime
from sqlalchemy import select, func

from audiobiblio.core.time import utcnow
from typing import Optional
from urllib.parse import urlparse, urlunparse

import structlog

from audiobiblio.core.db.session import get_session
from audiobiblio.core.db.models import (
    Station, Program, Series, Work, Episode, EpisodeAlias,
    AvailabilityStatus, DownloadJob, JobStatus, FieldOrigin,
    Asset, AssetType, AssetStatus,
)
from audiobiblio.core.provenance import has_manual, record_value
from audiobiblio.core.urls import is_media_url as _is_media_url
from audiobiblio.dedupe.identity import (
    find_same_audio, propose_clean_variant, record_alias,
)
from audiobiblio.dedupe.matching import is_generic_title
from audiobiblio.dedupe.upgrades import evaluate_reair
from audiobiblio.library.pipelines.checks import plan_downloads
from audiobiblio.library.pipelines.completeness import complete_audio_count

log = structlog.get_logger()

# Trailing numeric re-air suffix pattern
_REAIR_SUFFIX_RE = re.compile(r"-\d{7,}$")


def _norm_url(u: str | None) -> str:
    if not u:
        return ""
    try:
        p = urlparse(u.strip())
        host = (p.netloc or "").lower()
        path = p.path.rstrip("/")
        return urlunparse((p.scheme, host, path, "", "", ""))
    except Exception:
        return u.strip().rstrip("/")


def _norm_url_strip_reair(u: str | None) -> str:
    norm = _norm_url(u)
    if not norm:
        return ""
    try:
        p = urlparse(norm)
        path = _REAIR_SUFFIX_RE.sub("", p.path)
        return urlunparse((p.scheme, p.netloc, path, "", "", ""))
    except Exception:
        return norm


def _get_or_create_station(session, code: str, name: Optional[str], website: Optional[str]):
    st = session.query(Station).filter_by(code=code).first()
    if st: return st
    st = Station(code=code, name=name or code, website=website)
    session.add(st); session.flush()
    return st

def _guess_station_from_uploader(uploader: Optional[str]) -> tuple[str, str|None, str|None]:
    if not uploader:
        return ("mujrozhlas", "mujrozhlas.cz", "https://www.mujrozhlas.cz")
    u = uploader.lower()
    if "vltava" in u: return ("CRo3", "Vltava", "https://vltava.rozhlas.cz")
    if "dvojka" in u: return ("CRo2", "Dvojka", "https://dvojka.rozhlas.cz")
    if "radiozurnal" in u or "radiožurnál" in u: return ("CRo1", "Radiožurnál", "https://radiozurnal.rozhlas.cz")
    if "junior" in u: return ("CRoJun", "Rádio Junior", "https://junior.rozhlas.cz")
    if "plus" in u: return ("CRoPlus", "Plus", "https://plus.rozhlas.cz")
    if "wave" in u: return ("CRoW", "Wave", "https://wave.rozhlas.cz")
    if "brno" in u: return ("CRoBrno", "Brno", "https://brno.rozhlas.cz")
    return ("mujrozhlas", "mujrozhlas.cz", "https://www.mujrozhlas.cz")


def guess_station_from_url(url: Optional[str]) -> tuple[str, str|None, str|None] | None:
    """Guess station from a rozhlas.cz URL domain (more reliable than uploader)."""
    if not url:
        return None
    try:
        from urllib.parse import urlparse
        netloc = urlparse(url).netloc.lower()
    except Exception:
        return None
    # Single source of truth: seed.STATION_MAP holds every station's website —
    # match by netloc so ALL regional stations (olomouc, zlin, …) resolve,
    # not just the hand-listed few this function used to know.
    from audiobiblio.seed import STATION_MAP
    for code, (name, website) in STATION_MAP.items():
        if website and urlparse(website).netloc.lower() == netloc:
            return (code, name, website)
    # Unknown <sub>.rozhlas.cz subdomain — degrade gracefully to a per-sub code.
    if netloc.endswith(".rozhlas.cz"):
        sub = netloc.split(".")[0]
        return (f"CRo-{sub}", f"CRo {sub}", f"https://{netloc}")
    return None


def _add_alias(session, episode: Episode, url: str, ext_id: str | None = None,
               discovery_source: str | None = None):
    """Add an EpisodeAlias if it doesn't already exist."""
    norm = _norm_url(url)
    existing = session.query(EpisodeAlias).filter_by(
        episode_id=episode.id, url=norm
    ).first()
    if not existing:
        alias = EpisodeAlias(
            episode_id=episode.id,
            url=norm,
            ext_id=ext_id,
            discovery_source=discovery_source,
        )
        session.add(alias)
        log.debug("alias_added", episode_id=episode.id, url=norm)


def _norm_program_name(name: str) -> str:
    """Program-identity normalization: unidecoded, lowercase, trailing
    dots/ellipsis stripped."""
    from unidecode import unidecode
    return unidecode(name or "").lower().rstrip(" .…")


def clean_episode_title(title: str | None, work_title: str | None,
                        work_author: str | None) -> str | None:
    """Strip the author/album echo from an episode title (user rule: track
    titles carry only the per-part payload — 'John Wyndham: Den trifidu -
    Kracejici rostliny' -> 'Kracejici rostliny')."""
    if not title:
        return title
    from unidecode import unidecode as _u
    t = _u(title).strip()
    def _n(x):
        return _u(x or "").lower().strip()
    # 1) drop leading "Author:" when it names the work's author
    if work_author and ":" in t:
        prefix, rest = t.split(":", 1)
        if _n(prefix) and (_n(prefix) in _n(work_author) or _n(work_author) in _n(prefix)):
            t = rest.strip()
    # 2) drop the leading album echo + separator
    wt = _n(work_title)
    if wt:
        tn = _n(t)
        if tn.startswith(wt):
            rest = t[len(wt):].strip()
            rest = rest.lstrip("-–:.").strip()
            if rest:
                t = rest
    return t or _u(title)


def _find_existing_episode(session, url: str, ext_id: str | None, work: Work | None):
    """
    Check for an existing episode that matches this URL or ext_id.
    Returns (episode, match_reason) or (None, None).
    """
    # 1. ext_id match on Episode
    if ext_id:
        ep = session.query(Episode).filter_by(ext_id=ext_id).first()
        if ep:
            return ep, "ext_id"

    # 2. URL match on EpisodeAlias
    norm = _norm_url(url)
    if norm:
        alias = session.query(EpisodeAlias).filter_by(url=norm).first()
        if alias:
            ep = session.get(Episode, alias.episode_id)
            if ep:
                # Guard: if incoming has ext_id that differs from existing ep's ext_id → different episodes
                if not (ext_id and ep.ext_id and ext_id != ep.ext_id):
                    return ep, "alias_url"

    # 3. Stripped URL match (re-air detection) on Episode.url
    stripped = _norm_url_strip_reair(url)
    if stripped and stripped != norm:
        # Check all episodes in the same work
        if work:
            for ep in work.episodes:
                ep_stripped = _norm_url_strip_reair(ep.url)
                if ep_stripped == stripped:
                    if ext_id and ep.ext_id and ext_id != ep.ext_id:
                        continue  # distinct ext_ids: skip
                    return ep, "url_reair"

    return None, None


MIN_TITLE_MATCH_LEN = 15

# find_same_audio() reasons: another discovery path's key for audio we
# already have — such a match only enriches, it never takes over the row.
_SAME_AUDIO_REASONS = frozenset({"alias_ext_id", "media_url", "part_duration"})


def _find_unkeyed_by_title(session, item_title: str | None, work_title: str | None,
                           author: str | None) -> Episode | None:
    """An episode indexed WITHOUT a media id (archive stub, page-only crawl)
    whose exact title the incoming keyed entry carries — the same broadcast
    re-appearing live (2026-10-09: two re-aired fairy tales were created
    anew next to their GONE archive stub AND an already-downloaded copy).
    Long titles only, so generic titles never merge. Several hits (older
    duplicates) → the best one: downloaded audio, then live, then newest —
    so a re-air of something we own never triggers a second download."""
    if not item_title:
        return None
    from unidecode import unidecode
    forms = {unidecode(item_title).strip(),
             (clean_episode_title(item_title, work_title, author) or "").strip()}
    forms = {f for f in forms if len(f) >= MIN_TITLE_MATCH_LEN}
    if not forms:
        return None
    hits = session.query(Episode).filter(Episode.ext_id.is_(None),
                                         Episode.title.in_(forms)).limit(20).all()
    if not hits:
        return None

    def rank(ep: Episode) -> tuple:
        owned = any(a.type == AssetType.AUDIO and a.status == AssetStatus.COMPLETE
                    for a in ep.assets)
        live = ep.availability_status == AvailabilityStatus.AVAILABLE
        return (owned, live, ep.id)
    return max(hits, key=rank)


def _maybe_revive_gone_episode(session, ep: Episode, new_url: str):
    """
    If an episode is GONE but we have a working re-air URL, update it
    and re-queue downloads.
    """
    if ep.availability_status != AvailabilityStatus.GONE:
        return

    old_url = ep.url
    ep.url = new_url
    ep.availability_status = AvailabilityStatus.AVAILABLE
    ep.last_seen_at = utcnow()
    log.info("revived_gone_episode", episode_id=ep.id, old_url=old_url, new_url=new_url)

    # Re-queue failed/pending jobs
    failed_jobs = session.query(DownloadJob).filter(
        DownloadJob.episode_id == ep.id,
        DownloadJob.status.in_([JobStatus.ERROR, JobStatus.WATCH]),
    ).all()
    for job in failed_jobs:
        job.status = JobStatus.PENDING
        job.error = None
        log.info("requeued_job", job_id=job.id, episode_id=ep.id)


def _apply_gap_fill_priority(session, ep: "Episode", work: "Work") -> None:
    """Boost ep.priority to 10 when the work has expected_total set and have < expected_total.

    Called only for newly created episodes (not for existing-episode updates).
    'have' is computed via a lightweight SQL count of COMPLETE AUDIO assets.
    Cross-source hunting engine is deferred (phase 5+).
    """
    if work.expected_total is None:
        return

    have = complete_audio_count(session, work.id)

    if have < work.expected_total:
        # a negative priority is a deliberate policy demotion (serials /
        # music cycles, acquire/priority.py) — gap-fill must not undo it
        if 0 <= (ep.priority or 0) < 10:
            ep.priority = 10
        log.debug("gap_fill_priority", episode_id=ep.id, work_id=work.id,
                  have=have, expected=work.expected_total)


def _norm_prog_url(url: Optional[str]) -> str:
    if not url:
        return ""
    u = url.split("?")[0].split("#")[0].rstrip("/").lower()
    return u.replace("://www.", "://").replace("http://", "https://")


def _book_work_for(session, program, work_title, series_name, item_title):
    """In a book program a work named after the show is not a book: each
    book gets its own work (an existing one when the same book is known).
    Returns (work_title, existing work or None)."""
    from audiobiblio.library.pipelines.auto_finalize import DESTINATIONS
    from audiobiblio.library.pipelines.program_resolve import (
        book_key, find_book_work, norm_name,
    )
    layout = DESTINATIONS.get(norm_name(program.name), (None, None))[1]
    show_names = {norm_name(series_name), norm_name(program.name)}
    if layout != "book" or norm_name(work_title) not in show_names \
            or book_key(item_title) is None:
        return work_title, None
    existing = find_book_work(session, program, item_title)
    if existing is not None:
        return existing.title, existing
    from audiobiblio.library.book_meta import parse_book_title
    meta = parse_book_title(item_title)
    return (f"{meta.author}: {meta.title}" if meta.author else meta.title), None


def upsert_from_item(session, *,
                     url: str,
                     item_title: str,
                     series_name: Optional[str],
                     author: Optional[str],
                     uploader: Optional[str],
                     program_name: Optional[str] = None,
                     program_url: Optional[str] = None,
                     source_url: Optional[str] = None,
                     genre: Optional[str] = None,
                     channel_label: Optional[str] = None,
                     work_title: Optional[str] = None,
                     episode_number: Optional[int] = None,
                     ext_id: Optional[str] = None,
                     discovery_source: Optional[str] = None,
                     priority: int = 0,
                     summary: Optional[str] = None,
                     published_at: Optional[datetime] = None,
                     duration_ms: Optional[int] = None):
    # Station — prefer URL-based detection (vltava.rozhlas.cz → CRo3), fall back to uploader
    # No program from the caller (yt-dlp crawler, manual ingest, CLI): find
    # the real one before falling back to the catch-all (live 2026-11-11:
    # 10,404 episodes in "mujrozhlas", Radioseriál books glued together).
    resolved = None
    if not program_name:
        from audiobiblio.library.pipelines.program_resolve import resolve_program
        resolved = resolve_program(session, source_url or url, names=(series_name,))
    if resolved is not None:
        st = resolved.station
        st_url = st.website
    else:
        station_info = guess_station_from_url(source_url) or _guess_station_from_uploader(uploader)
        code, st_name, st_url = station_info
        st = _get_or_create_station(session, code=code, name=st_name, website=st_url)

    # Program — identity is NORMALIZED, not exact-string: "Stopy, fakta,
    # tajemství...", "Stopy, fakta, tajemstvi" and the diacritic form are
    # ONE program (exact matching created the same program three times).
    prog_name = program_name or uploader or "mujrozhlas"
    target_norm = _norm_program_name(prog_name)
    station_progs = session.query(Program).filter_by(station_id=st.id).all()
    # The program URL is the stronger identity: page headings and target
    # names differ ("Dobré dopoledne" vs "Dobré dopoledne s Českým rozhlasem
    # Olomouc" became two programs with one URL). Station-root URLs are the
    # default for unknown programs and never identify one.
    want_url = _norm_prog_url(program_url)
    prog = resolved or next((p for p in station_progs
                             if want_url and want_url != _norm_prog_url(st_url)
                             and _norm_prog_url(p.url) == want_url), None)
    if prog is None:
        prog = next((p for p in station_progs
                     if _norm_program_name(p.name) == target_norm), None)
    if not prog:
        prog = Program(station_id=st.id, name=prog_name, url=program_url or st_url)
        if genre:
            prog.genre = genre
        if channel_label:
            prog.channel_label = channel_label
        session.add(prog); session.flush()
    else:
        # Update genre/channel_label if provided and not already set
        if genre and not prog.genre:
            prog.genre = genre
        if channel_label and not prog.channel_label:
            prog.channel_label = channel_label

    # Series
    series_name = series_name or prog_name
    series = session.query(Series).filter_by(program_id=prog.id, name=series_name).first()
    if not series:
        series = Series(program_id=prog.id, name=series_name, url=url)
        session.add(series); session.flush()

    # Work
    # One spelling per book: station headings differ only by non-breaking
    # spaces and each variant became its own half-complete work.
    work_title = " ".join((work_title or series_name).split())
    book_work = None
    if resolved is not None:
        work_title, book_work = _book_work_for(session, resolved, work_title,
                                               series_name, item_title)
    if work_title:
        # Book titles carry the author as a prefix ("Václav Erben: Pastvina
        # zmizelých…") — the prefix IS the book author and WINS over the
        # scraped artist/creator, which on rozhlas articles is the article
        # byline (autor pořadu, e.g. "Michaela Sladká" — not the book author).
        from audiobiblio.library.segmentation import _parse_episode_title
        from unidecode import unidecode as _ud
        prefix_author, _rest, _hp, _pn = _parse_episode_title(work_title)
        if prefix_author:
            author = _ud(prefix_author)
        elif author:
            author = _ud(author)  # tag-bound => ASCII
    work = book_work or session.query(Work).filter(
        Work.series_id == series.id,
        func.replace(Work.title, "\xa0", " ") == work_title).first()
    if not work:
        work = Work(series_id=series.id, title=work_title, author=author)
        session.add(work); session.flush()
    elif author and not work.author:
        work.author = author

    # Re-air / alias detection before creating a new Episode
    existing_ep, match_reason = _find_existing_episode(session, url, ext_id, work)
    if existing_ep is None and ext_id:
        existing_ep = _find_unkeyed_by_title(session, item_title, work_title, author)
        match_reason = "title_unkeyed" if existing_ep else None
    if existing_ep is None:
        # Same audio known under another path's key (rAPI UUID vs numeric
        # yt-dlp id, same stream, same part+duration) — attach, never a
        # second row + second download (live 2026-11-07, Povidka parts 3-5).
        existing_ep, match_reason = find_same_audio(
            session, url=url, ext_ids={ext_id}, work_id=work.id,
            episode_number=episode_number, duration_ms=duration_ms)
    same_audio = match_reason in _SAME_AUDIO_REASONS
    if existing_ep:
        # This is a known episode — add alias and possibly revive
        if same_audio:
            record_alias(session, existing_ep, url, ext_id, discovery_source)
            propose_clean_variant(session, existing_ep, url, duration_ms)
        else:
            _add_alias(session, existing_ep, url, ext_id=ext_id,
                       discovery_source=discovery_source)
        _maybe_revive_gone_episode(session, existing_ep, url)
        # Re-air match: evaluate for upgrade candidate (ad-suspect detection, spec §4.2)
        # duration_ms is the candidate's duration from the caller (upsert_from_item param).
        # owned duration is taken from existing_ep.duration_ms inside evaluate_reair.
        if match_reason == "url_reair":
            try:
                evaluate_reair(session, existing_ep, url, candidate_duration_ms=duration_ms)
            except Exception:
                log.warning(
                    "evaluate_reair_failed",
                    episode_id=existing_ep.id,
                    candidate_url=url,
                    exc_info=True,
                )
        # Title follows the ext_id (the media identity), exactly like url:
        # when the source entry for THIS ext_id says a different title, the
        # source wins — a stale foreign title glued to the ext in the July
        # clobber era must self-heal (live case: Trifid part 1 carrying a
        # Lehtonen title). Longer-title enrichment still applies to weaker
        # match reasons; MANUAL always wins.
        if item_title and not is_generic_title(item_title) \
                and not has_manual(session, "episode", existing_ep.id, "title"):
            incoming = clean_episode_title(
                item_title, existing_ep.work.title if existing_ep.work else None,
                existing_ep.work.author if existing_ep.work else None)
            if match_reason == "ext_id":
                if incoming != existing_ep.title:
                    existing_ep.title = incoming
            elif same_audio:
                # another path's view of the same audio only fills gaps
                # (its ASCII title must not replace the rAPI diacritic one)
                if not existing_ep.title:
                    existing_ep.title = incoming
            elif (not existing_ep.title
                  or len(incoming) > len(existing_ep.title)):
                existing_ep.title = incoming
        # Guard: never overwrite a MANUAL author with a scraped one.
        # Only set author if empty AND no MANUAL override exists.
        if author and not existing_ep.work.author and not has_manual(session, "work", existing_ep.work_id, "author"):
            existing_ep.work.author = author
        if ext_id and not existing_ep.ext_id:
            existing_ep.ext_id = ext_id
        # ext_id is the strongest identity — when it matched, the episode's
        # url follows the incoming page (pages move, media ids don't). This
        # also self-heals urls clobbered by the pre-guard number fallback.
        if (match_reason == "ext_id" and url and url != existing_ep.url
                and not (_is_media_url(url) and not _is_media_url(existing_ep.url))):
            # …but a bare audio link (rAPI has no page URL) never replaces
            # the page URL the archive/alias lookups key on
            existing_ep.url = url
        if discovery_source and not (same_audio and existing_ep.discovery_source):
            # the path that first found the audio keeps the credit (rAPI
            # rows must stay recognisable as the preferred clean variant)
            existing_ep.discovery_source = discovery_source
        if priority and priority > existing_ep.priority:
            existing_ep.priority = priority
        # Enrich with richer metadata (non-empty replaces empty)
        if summary and not existing_ep.summary:
            existing_ep.summary = summary
        if published_at and not existing_ep.published_at:
            existing_ep.published_at = published_at
        if duration_ms and not existing_ep.duration_ms:
            existing_ep.duration_ms = duration_ms
        # Record SCRAPED provenance observations (failure must never break ingest).
        # Author is recorded on existing_ep.work_id (the episode's actual Work), so that
        # the MANUAL guard and provenance queries always target the right entity.
        _prov_src = discovery_source or "scrape"
        _ep_title_prov = item_title if (item_title and not is_generic_title(item_title)) else None
        try:
            if _ep_title_prov is not None:
                record_value(session, "episode", existing_ep.id, "title", _ep_title_prov, FieldOrigin.SCRAPED, _prov_src)
            if summary:
                record_value(session, "episode", existing_ep.id, "description", summary, FieldOrigin.SCRAPED, _prov_src)
            if author:
                record_value(session, "work", existing_ep.work_id, "author", author, FieldOrigin.SCRAPED, _prov_src)
            record_value(session, "work", existing_ep.work_id, "title", work_title, FieldOrigin.SCRAPED, _prov_src)
        except Exception:
            log.warning("record_provenance_failed", episode_id=existing_ep.id, exc_info=True)
        # The Work/Series created above for THIS container may be an empty
        # shell: the episode already lives in another work (same ext_id
        # discovered via a different program page — e.g. a station article
        # re-listing a book ingested from mujrozhlas). Shells confuse the
        # works list ("proc z toho vznikla duplicita?"), so drop them.
        # …unless the container is a different serial that re-airs this
        # recording as its part N (Bohouš svině = part 2 of Dokumentární
        # povídky): then the serial borrows the episode — no second download.
        if work.id != existing_ep.work_id and episode_number:
            from audiobiblio.library.pipelines.shared_parts import link_shared_part
            link_shared_part(session, existing_ep, work, episode_number)
        if work.id != existing_ep.work_id and not work.episodes:
            session.delete(work)
            if series.id != existing_ep.work.series_id and not (
                session.query(Work).filter_by(series_id=series.id).count()
            ):
                session.delete(series)
        session.commit()
        log.debug("upsert_existing", episode_id=existing_ep.id, reason=match_reason)
        return existing_ep, existing_ep.work

    # Chapter/episode titles are tag-bound => ASCII (user rule); the full
    # original text survives in summary/meta_json. Author/album echo is
    # stripped — track titles carry only the per-part payload.
    if item_title:
        item_title = clean_episode_title(item_title, work_title, author)

    # Neutralise generic/placeholder titles before any title assignment.
    # Falls through to the "Episode N" fallback below.
    if item_title and is_generic_title(item_title):
        item_title = None

    # Episode — check by work_id + episode_number (original logic).
    # Guard: within a catch-all work MULTIPLE books share the number space
    # (Garp part 1 vs Služebnice part 1) — a conflicting ext_id means a
    # different media item, never a match. Found live: this fallback
    # clobbered titles+urls of a whole book's parts with another book's.
    ep = None
    if episode_number is not None:
        candidate = session.query(Episode).filter_by(
            work_id=work.id, episode_number=episode_number
        ).first()
        if candidate is not None and not (
            ext_id and candidate.ext_id and ext_id != candidate.ext_id
        ):
            ep = candidate

    if not ep:
        ep = Episode(
            work_id=work.id,
            episode_number=episode_number,
            title=item_title or f"Episode {episode_number or 1}",
            url=url,
            ext_id=ext_id,
            discovery_source=discovery_source,
            priority=priority,
            summary=summary,
            published_at=published_at,
            duration_ms=duration_ms,
        )
        session.add(ep)
        session.flush()
        # Gap-fill priority: if this work has a gap, boost priority to 10.
        # Deferred: cross-source hunting engine (phase 5+).
        _apply_gap_fill_priority(session, ep, work)
    else:
        if item_title and not has_manual(session, "episode", ep.id, "title"):
            ep.title = item_title or ep.title
        ep.url = url or ep.url
        if ext_id and not ep.ext_id:
            ep.ext_id = ext_id
        if discovery_source:
            ep.discovery_source = discovery_source
        if priority and priority > ep.priority:
            ep.priority = priority
        if summary and not ep.summary:
            ep.summary = summary
        if published_at and not ep.published_at:
            ep.published_at = published_at
        if duration_ms and not ep.duration_ms:
            ep.duration_ms = duration_ms
    # Flush so new ep gets a DB id before recording provenance
    session.flush()
    # Record SCRAPED provenance observations (failure must never break ingest).
    # item_title is None here if it was generic (guard applied at line above).
    # Decision: only record episode title when item_title survived the generic guard
    # (i.e. is not None at this point), so the "Episode N" fallback is never stored
    # as a provenance observation.
    _prov_src = discovery_source or "scrape"
    try:
        if item_title is not None:
            record_value(session, "episode", ep.id, "title", item_title, FieldOrigin.SCRAPED, _prov_src)
        if summary:
            record_value(session, "episode", ep.id, "description", summary, FieldOrigin.SCRAPED, _prov_src)
        if author:
            record_value(session, "work", work.id, "author", author, FieldOrigin.SCRAPED, _prov_src)
        record_value(session, "work", work.id, "title", work_title, FieldOrigin.SCRAPED, _prov_src)
    except Exception:
        log.warning("record_provenance_failed", episode_id=ep.id, exc_info=True)
    session.commit()

    # Also add the URL as an alias for future dedup
    _add_alias(session, ep, url, ext_id=ext_id, discovery_source=discovery_source)
    session.commit()

    return ep, work

def queue_assets_for_episode(session, episode_id: int, approval_mode=None):
    return plan_downloads(session, episode_id, approval_mode=approval_mode)
