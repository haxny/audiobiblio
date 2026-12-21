"""Narrator (and missing author) from the station's book page.

Parts discovered through rAPI carry no credits, so finished books waited for
metadata forever although the station page says 'Čte: X' / 'Účinkují: X, Y'
(live 2026-12-21: 23 Radiokniha books).
"""
from __future__ import annotations

import re
import urllib.request
from dataclasses import dataclass
from html import unescape
from typing import Callable

import structlog
from sqlalchemy import and_, select
from sqlalchemy.orm import Session
from unidecode import unidecode

from audiobiblio.core.db.models import (
    Asset, AssetStatus, AssetType, Episode, FieldOrigin, MetadataValue, Program,
    Series, Work,
)
from audiobiblio.core.provenance import record_value
from audiobiblio.library.pipelines.auto_finalize import (
    DESTINATIONS, _norm, book_narrator,
)
from audiobiblio.library.pipelines.program_resolve import book_key
from audiobiblio.sources.rozhlas_station import discover_articles, is_station_program_url

log = structlog.get_logger()

SOURCE = "station_page"
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S)
# the credits box ('<strong>Čte:</strong> X </div>') or a line in the article
# text ('Účinkuje: </strong>X<strong><br />')
_CREDIT_RE = re.compile(r"(?:Čte|Čtou|Účinkuje|Účinkují|Vypráví)\s*:\s*(?:</strong>)?"
                        r"((?:(?!</div>|</p>|<br|<strong).)*)", re.S)
_TAG_RE = re.compile(r"<[^>]+>")
_UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


@dataclass(frozen=True)
class BookPage:
    heading: str
    narrator: str | None
    audio_ids: frozenset[str]


def _text(fragment: str) -> str:
    return " ".join(unescape(_TAG_RE.sub(" ", fragment)).split())


def parse_book_page(html: str) -> BookPage:
    h1 = _H1_RE.search(html)
    credit = _CREDIT_RE.search(html)
    narrator = None
    if credit:
        names = [n.strip(" .") for n in re.split(r",| a ", _text(credit.group(1)))]
        narrator = unidecode(", ".join(n for n in names if n)) or None
    return BookPage(_text(h1.group(1)) if h1 else "", narrator,
                    frozenset(_UUID_RE.findall(html)))


def _fetch(url: str) -> str:
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read().decode("utf-8", "replace")


def _matches(work: Work, page: BookPage) -> bool:
    if any(e.ext_id in page.audio_ids for e in work.episodes if e.ext_id):
        return True
    mine, theirs = book_key(work.title), book_key(page.heading)
    return bool(mine and theirs and mine[1] == theirs[1])


def fill_station_credits(session: Session,
                         fetch: Callable[[str], str] = _fetch) -> list[int]:
    """Record narrator/author for unshelved books of book programs from their
    station pages. Returns the ids of the works that gained something."""
    programs = [p for p in session.query(Program).all()
                if DESTINATIONS.get(_norm(p.name), (None, None))[1] == "book"
                and is_station_program_url(p.url)]
    names = {_norm(p.name) for p in programs}
    ids = [pid for pid, pname in session.query(Program.id, Program.name)
           if _norm(pname) in names]
    if not ids:
        return []
    # downloaded, not yet shelved books only — loading a whole program index
    # into the ORM has OOM-killed the container before
    downloaded = Work.episodes.any(Episode.assets.any(and_(
        Asset.type == AssetType.AUDIO, Asset.status == AssetStatus.COMPLETE)))
    shelved = select(MetadataValue.entity_id).where(
        MetadataValue.entity_type == "work", MetadataValue.field == "final_path")
    works = session.query(Work).join(Series).filter(
        Series.program_id.in_(ids), downloaded, Work.id.not_in(shelved)).all()
    waiting: dict[str, list[Work]] = {}
    for work in works:
        if not book_narrator(session, work.episodes):
            waiting.setdefault(_norm(work.series.program.name), []).append(work)

    filled: list[int] = []
    for program in programs:
        todo = waiting.pop(_norm(program.name), None)
        if not todo:
            continue
        try:
            articles = discover_articles(fetch(program.url), program.url)
        except OSError as e:
            log.warning("station_credits_listing_failed", url=program.url, error=str(e))
            continue
        for url in articles:
            try:
                page = parse_book_page(fetch(url))
            except OSError as e:
                log.warning("station_credits_page_failed", url=url, error=str(e))
                continue
            if not page.narrator:
                continue
            key = book_key(page.heading)
            for work in [w for w in todo if _matches(w, page)]:
                for ep in work.episodes:
                    record_value(session, "episode", ep.id, "narrator", page.narrator,
                                 FieldOrigin.SCRAPED, SOURCE)
                prefix, sep, _rest = page.heading.partition(":")
                if not work.author and key and key[0] and sep:
                    work.author = unidecode(prefix.strip())
                    record_value(session, "work", work.id, "author", work.author,
                                 FieldOrigin.SCRAPED, SOURCE)
                filled.append(work.id)
                todo.remove(work)
    session.commit()
    return filled
